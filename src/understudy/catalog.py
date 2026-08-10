"""Understudy — the persistent catalog for opt-in "tracked collection" tasks.

Where `ledger.py` stores the LIVE watch set (pruning items the agent no longer
reports, because that set is fed back as the next run's memory), this module keeps
a DURABLE, deduplicated record of everything a task has ever seen. A task opts in
with ``catalog=True``; then every successful run's ``state`` is upserted here — new
items inserted, already-seen items refreshed, and items no longer reported marked
``gone`` (kept, never deleted). Owner-set status/notes on a row are never touched.

Dedupe identity
---------------
When the task declares ``catalog_identity`` (a list of fields — an attribute name,
or the special "title"/"url"), the app computes the row key DETERMINISTICALLY from
those fields' NORMALIZED values (lowercased, punctuation collapsed). That means the
same real-world item collapses to one row across runs no matter how the agent worded
its own key, and no matter whether it fell out of the fed-back memory and came back —
which is the common disappear/reappear pattern in a long-running search. If identity
is unset, or an item is missing one of the identity fields, we fall back to the
agent's own ``key`` (never a partial key), so an item is always catalogued somewhere.

Like the tracked-field journal in `ledger.save_state`, this is a pure sidecar: it
reads the same ``state`` the ledger already has and NEVER affects change detection or
the alert decision. The runner calls it only on a successful observation run.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import db
from .logging_setup import get_logger
from .models import CatalogItem, now_utc

log = get_logger("catalog")


def _norm(value) -> str:
    """Normalize a field value for keying: lowercase, and collapse every run of
    non-alphanumeric characters to a single '-'. So "Acme, Inc." and "Acme  Inc"
    and "acme inc" all become "acme-inc"."""
    return re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")


def identity_key(item: dict, identity_fields: list[str]) -> str:
    """Deterministic key from an item's identity fields. "title"/"url" read the item's
    top-level fields; any other name reads ``attributes[name]``. Returns "" if ANY
    identity field is missing/empty for this item, so the caller falls back to the
    agent's own key rather than mint a partial (collision-prone) key."""
    attrs = item.get("attributes") or {}
    if not isinstance(attrs, dict):
        attrs = {}
    parts: list[str] = []
    for f in identity_fields:
        if f == "title":
            raw = item.get("title", "")
        elif f == "url":
            raw = item.get("url", "")
        else:
            raw = attrs.get(f, "")
        norm = _norm(raw)
        if not norm:
            return ""          # missing identity component → signal fallback
        parts.append(norm)
    return "|".join(parts)


def save_catalog(db_path: Path, task_id: int, state: list, run_id: str = "",
                 identity_fields: list[str] | None = None) -> tuple[int, int, int]:
    """Upsert the agent's current ``state`` into the task's persistent catalog.

    ``identity_fields`` (from ``task.catalog_identity``) drives deterministic keying;
    empty/None means use the agent's own ``key`` (backward-compatible). Returns
    ``(new, refreshed, gone)``. Malformed / keyless / duplicate items are skipped
    defensively, mirroring `ledger.save_state`."""
    identity_fields = [f for f in (identity_fields or []) if f]
    now = now_utc()
    existing = {c.item_key: c for c in db.list_catalog_items(db_path, task_id)}
    seen: set[str] = set()
    new = refreshed = 0
    for item in state or []:
        if not isinstance(item, dict):
            continue
        # Deterministic key from the declared identity, else the agent's own key.
        key = identity_key(item, identity_fields) if identity_fields else ""
        if not key:
            key = str(item.get("key", "")).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        title = str(item.get("title", "")).strip()
        url = str(item.get("url", "")).strip()
        fields = item.get("attributes") or {}
        if not isinstance(fields, dict):
            fields = {"value": fields}
        prior = existing.get(key)
        db.upsert_catalog_item(db_path, CatalogItem(
            task_id=task_id, item_key=key, title=title, url=url, fields=fields,
            status="active", last_run_id=run_id,
            first_seen=prior.first_seen if prior else now, last_seen=now,
        ))
        if prior is None:
            new += 1
        else:
            refreshed += 1
    gone = db.mark_catalog_gone(db_path, task_id, seen)
    if new or gone:
        log.info("catalog task=%s: %d new, %d refreshed, %d marked gone (%d key(s) this run)",
                 task_id, new, refreshed, gone, len(seen))
    return new, refreshed, gone

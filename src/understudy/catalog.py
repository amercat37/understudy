"""Understudy — the persistent catalog for opt-in "tracked collection" tasks.

Where `ledger.py` stores the LIVE watch set (pruning items the agent no longer
reports, because that set is fed back as the next run's memory), this module keeps
a DURABLE, deduplicated record of everything a task has ever seen. A task opts in
with ``catalog=True``; then every successful run's ``state`` is upserted here — new
items inserted, already-seen items refreshed, and items no longer reported marked
``gone`` (kept, never deleted). Owner-set status/notes on a row are never touched.

Like the tracked-field journal in `ledger.save_state`, this is a pure sidecar: it
reads the same ``state`` the ledger already has and NEVER affects change detection
or the alert decision. The runner calls it only on a successful observation run, so
a failed/partial load (could_not_check / error / needs_login) simply never reaches
here and the catalog is left exactly as it was.

Divergence from the ledger, by design: the ledger debounces removals (miss_count)
to avoid a truncated snapshot firing false "gone" *alerts*. The catalog fires no
alerts and marking an item gone is fully reversible (it flips back to active the
moment it's reported again) and never disturbs the owner's status/notes — so a
transient gone/active flip is harmless and no debounce is warranted for v1.
"""
from __future__ import annotations

from pathlib import Path

from . import db
from .logging_setup import get_logger
from .models import CatalogItem, now_utc

log = get_logger("catalog")


def save_catalog(db_path: Path, task_id: int, state: list, run_id: str = "") -> tuple[int, int, int]:
    """Upsert the agent's current ``state`` into the task's persistent catalog.

    ``state`` is the same list of ``{key, title, url, attributes}`` dicts the ledger
    consumes. Returns ``(new, refreshed, gone)``:

    * **new**       — keys never seen before → inserted, ``first_seen`` = now.
    * **refreshed** — keys seen before → ``last_seen`` = now, fields/title/url updated,
      status forced back to ``active`` (so a returned item revives), owner fields kept.
    * **gone**      — active rows whose key isn't in this run's set → marked ``gone``.

    Malformed / keyless / duplicate items are skipped defensively, mirroring
    `ledger.save_state`."""
    now = now_utc()
    existing = {c.item_key: c for c in db.list_catalog_items(db_path, task_id)}
    seen: set[str] = set()
    new = refreshed = 0
    for item in state or []:
        if not isinstance(item, dict):
            continue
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

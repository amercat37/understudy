"""Understudy — the watch state store (hybrid Model B).

The app no longer diffs snapshots. Each run the AGENT compares the live page to
what it reported last time and returns its own judgment (`changes`) plus the full
current `state`. This module just persists that state so it can be

  (a) shown on the task page ("here's what I'm watching"), and
  (b) fed back to the agent next run as memory to compare against.

Change detection lives in the agent, where the page evidence actually is — see
`docs/DECISION-ledger-vs-agent-judgment.md`. A run that couldn't observe
(could_not_check / error / needs_login) leaves the stored state untouched, so a
failed load never disturbs the memory.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import db
from .logging_setup import get_logger
from .models import Observation, now_utc

log = get_logger("ledger")

# Cap how much prior state we feed back into the prompt as memory (context bound).
STATE_LOAD_LIMIT = 500


def load_state(db_path: Path, task_id: int, limit: int = STATE_LOAD_LIMIT) -> list[Observation]:
    """The task's last stored set — fed back to the agent as memory to compare."""
    return db.list_observations(db_path, task_id, active_only=True, limit=limit)


def _hist_value(v) -> str:
    """Stable string form of an attribute value for change-comparison + storage, so
    95 and "95" don't churn and dict/list order doesn't produce phantom changes."""
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, ensure_ascii=False)
    return str(v)


def save_state(db_path: Path, task_id: int, state: list,
               tracked_fields: list[str] | None = None, run_id: str = "",
               history_keep: int = 0) -> int:
    """Replace the task's stored set with the agent's current `state` (the agent's
    reported set is authoritative — the app does not second-guess it).

    Items still present keep their original `first_seen` (so the task page can show
    "watching since"); items no longer reported are pruned. Returns the count kept.
    Malformed/keyless/duplicate items are skipped defensively.

    If `tracked_fields` is given, each named attribute is JOURNALED append-on-change
    (first sight, or whenever its value differs from what we last stored) into
    `observation_history`. This is a pure sidecar — it reads the same prior/new
    values we already have here and NEVER affects change detection or the alert. The
    caller must only pass tracked_fields on a successful observation run, so a failed/
    partial load (could_not_check/error) simply journals nothing → a benign gap."""
    now = now_utc()
    tracked = [f for f in (tracked_fields or []) if f]
    existing = {o.item_key: o for o in db.list_observations(db_path, task_id)}
    seen: set[str] = set()
    journaled = 0
    for item in state or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key", "")).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        title = str(item.get("title", "")).strip()
        url = str(item.get("url", "")).strip()
        attrs = item.get("attributes") or {}
        if not isinstance(attrs, dict):
            attrs = {"value": attrs}
        prior = existing.get(key)
        # Journal tracked fields BEFORE the upsert overwrites prior.attributes.
        for f in tracked:
            if f not in attrs:
                continue  # agent didn't report it this run → nothing to record
            new_val = _hist_value(attrs.get(f))
            prior_val = _hist_value(prior.attributes.get(f)) if prior else None
            if prior_val is None or new_val != prior_val:  # first sight or changed
                db.append_field_history(db_path, task_id, key, f, new_val, run_id)
                journaled += 1
                if history_keep:
                    db.prune_field_history(db_path, task_id, key, f, history_keep)
        db.upsert_observation(db_path, Observation(
            task_id=task_id, item_key=key, title=title, url=url, attributes=attrs,
            fingerprint="", status="active",
            first_seen=prior.first_seen if prior else now, last_seen=now,
        ))
    pruned = 0
    for key in existing:
        if key not in seen:
            db.delete_observation(db_path, task_id, key)
            pruned += 1
    if pruned or journaled:
        log.info("ledger task=%s: state refreshed to %d item(s), %d pruned, %d field-change(s) journaled",
                 task_id, len(seen), pruned, journaled)
    return len(seen)

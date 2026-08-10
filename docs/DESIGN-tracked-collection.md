# Design Record: Tracked Collections (the persistent catalog)

**Status: BUILT (opt-in, additive). Feature branch `feature/tracked-collections`.**

A *tracked collection* turns any task into a durable, de-duplicated **catalog** of the
items it reports — one row per distinct item, kept over time, that you can browse and
annotate. It was motivated by job search (track source/company/salary; don't re-surface
the same posting as a "new" one every run) but is deliberately **generic**: jobs are its
first user, not a special case in the engine.

## Why this, and why generic

Two concerns drove it:
1. **"Record everything."** The live ledger (`observations`) is *current-state* memory —
   it prunes anything the agent stops reporting, so an item that drops off is gone. A job
   search wants the opposite: a permanent record of every posting ever seen, even after it
   delists.
2. **"Don't show me duplicates over time."** The same posting recurs run after run (and
   across sources); it should collapse to one row.

We considered forcing this onto `observation_history`, and rejected it. That table is a
**change journal** — "how did this one value drift over time" (a price ticking
$9.99 → $7.49). Jobs aren't drift items; they're **appear/disappear** items. A clean
catalog (one row per item, with status active|gone) is the wrong shape to reconstruct by
pivoting a tall per-field journal. So: **keep `observation_history` for drift** (prices),
**add a catalog for appear/disappear collections** (jobs, listings, new issues, grants,
papers…). Two complementary generic primitives; the engine never learns the word "job".

## What it is (data model)

A new table `catalog_items`, sibling to `observations`, but **durable**:

| column | meaning |
|---|---|
| `task_id, item_key` | UNIQUE — the dedupe key (deterministic from identity fields; see below) |
| `title, url, fields` | agent-observed; `fields` is the attribute JSON (source, company, salary…) |
| `status` | `active` \| `gone` — an unreported item is marked gone, **never deleted** |
| `owner_status, owner_notes` | **owner-set** (dashboard); a run NEVER writes these |
| `first_seen, last_seen, last_run_id` | provenance; `first_seen` is stable across runs |

Two Task columns opt in: `catalog` (bool) and `catalog_identity` (an ordered list of the
fields that identify a unique item — chosen with a checkbox picker in the task form, drawn
from the task's `tracked_fields` plus the special `title`/`url`). Which fields are captured
reuses the existing `tracked_fields`.

## How it runs (a pure sidecar)

`catalog.save_catalog(db_path, task_id, state, run_id)` is called from `runner` **right
after** `ledger.save_state`, inside the successful-observation branch, guarded by
`task.catalog`. It reads the same `state` the ledger already has and:

- inserts keys never seen (`first_seen` = now),
- refreshes keys seen before (`last_seen`, fields, status → active),
- marks active rows absent from this run `gone` (kept),
- and **never touches** `owner_status` / `owner_notes`.

It is best-effort (wrapped in try/except — a catalog failure is logged, never fails the
run) and, exactly like the tracked-field journal, it **never affects change detection,
the run status, or the notify decision**. A failed load (could_not_check / error /
needs_login) never reaches it, so a broken page can't false-mark items gone.

This is the same additive/opt-in/sidecar discipline as `observation_history`: a new
table + a new opt-in Task field + a gated call in the runner + a gated dashboard section.
A task that doesn't opt in sees byte-identical behavior and prompt.

## Dedupe = deterministic identity keys

When a task declares `catalog_identity`, the app computes the row key itself, in
`catalog.save_catalog`, from the **normalized values** of those fields (`title`/`url` read
the item's top-level fields; any other name reads `attributes[name]`). Normalization
lowercases and collapses every run of non-alphanumeric characters to `-`, so
`"Acme, Inc."`, `"ACME Inc"`, and `"acme inc"` all key to `acme-inc`, and a company+title
identity yields e.g. `crehana|tech-lead-python-remote-latam-full-time`. If identity is
unset, or an item is missing one of the identity fields, it **falls back to the agent's own
`key`** (never a partial key), so an item is always catalogued. A conditional prompt block
(added only when `task.catalog`) tells the agent which identity fields to report so the app
can build the key; for a non-catalog task the prompt is byte-identical to before.

Why deterministic and not the agent's free-form key (the original approach): the key no
longer depends on the agent wording it the same way each run, so the common **disappear →
reappear** pattern (a posting drops off the listing for a run, then returns) re-attaches to
the *same* row — carrying your status/notes — instead of spawning a blank duplicate. This
replaced an earlier agent-judgment design whose keys occasionally drifted (a reworded title
→ a duplicate row); that drift was observed live and is what motivated Fix B.

Live validation (python.org/jobs): run 1 catalogued the postings with deterministic
`company|title` keys; an immediate re-run → **0 new, all refreshed** (perfect dedupe);
narrowing the query marked the absent ones **gone but kept**; widening it back **revived
them onto the same rows** — zero duplicates — with `first_seen` and owner annotations
intact (the exact scenario that produced duplicate rows before Fix B).

## Retention

The catalog grows forever by design, so a bounded retention pass runs after each upsert
(`db.prune_catalog`, best-effort). Its rule protects everything you care about: it deletes
**only** rows that are `gone` **and** un-annotated **and** last seen more than
`catalog_retention_days` ago (global setting, default **90**, DB-overridable, `0` = keep
forever). Active rows and any row you gave a status or note are **never** pruned — your
application history is permanent. For a months-long search the catalog settles to
*everything currently open + everything you engaged with + a rolling ~90 days of recently
closed postings.*

## Owner annotations

Each catalog row carries an owner-set `status` (applied / interviewing / rejected / …)
and free-text `notes`, edited inline on the task page (`POST /task/<name>/catalog/<id>/edit`,
auth + CSRF + task-ownership checked). These are your columns: a run refreshes the
agent-observed fields around them and can mark a row gone, but it can never overwrite what
you wrote. This is the light, generic form of status tracking — not an ATS; a fuller
pipeline (stages/reminders) would be a later, optional layer on top, never in the core.

## Testing

43 hermetic tests in `tests/test_catalog.py` cover the DAO, the lifecycle
(dedupe / gone-keep / revive / owner-preservation / first_seen-stability), **deterministic
identity keying** (stable across agent-key churn, punctuation/case normalization,
missing-field and no-identity fallback, disappear→reappear merge, distinct company/same
title), **retention** (old-gone-unannotated pruned; active/annotated/recent kept; `0`
keeps all; config default+override), the prompt block (present only when enabled, names the
identity fields), the runner sidecar (upsert on success, skipped when off, best-effort on
failure, untouched on could_not_check, identity threaded through), and the web routes (form
round-trip, identity-subset validation, annotation, cross-task guard, auth, render). The
full suite stays green (**728 passed, no regressions**), and the whole flow — including the
deterministic re-attachment that the earlier drift motivated — was validated live
end-to-end on the dev instance.

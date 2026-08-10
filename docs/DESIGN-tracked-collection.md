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
| `task_id, item_key` | UNIQUE — the dedupe identity (agent-assigned `key`) |
| `title, url, fields` | agent-observed; `fields` is the attribute JSON (source, company, salary…) |
| `status` | `active` \| `gone` — an unreported item is marked gone, **never deleted** |
| `owner_status, owner_notes` | **owner-set** (dashboard); a run NEVER writes these |
| `first_seen, last_seen, last_run_id` | provenance; `first_seen` is stable across runs |

Two Task columns opt in: `catalog` (bool) and `catalog_key` (free-text identity hint,
e.g. `"company + title"`). Which fields are captured reuses the existing `tracked_fields`.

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

## Dedupe = agent judgment (with an honest caveat)

Identity is the agent's `state[].key`. A conditional prompt block (added only when
`task.catalog`) tells the agent to derive a **stable** key from the item's real-world
identity (`catalog_key`, e.g. company+title) and reuse it across runs, even across
sources/URL changes. Live testing (python.org/jobs): run 1 catalogued 28 postings; an
immediate re-run reproduced all 28 keys → **0 new, 28 refreshed** (perfect dedupe);
narrowing the query marked the absent ones **gone but kept**; widening it **revived**
them with `first_seen` and owner annotations intact.

**Caveat (accepted, per the ledger-vs-judgment decision):** agent keys can occasionally
drift (a title reworded run-to-run), producing a duplicate row rather than a merge. This
is low-harm by design — the catalog keeps raw rows, so a bad merge is recoverable and a
drift shows as a second row, never data loss. Dedupe quality also depends on the agent
seeing its prior keys as memory; because the catalog is *more* persistent than the
(pruned) ledger, the natural next improvement is to feed the catalog's own keys back as
memory, and/or derive the key app-side from the declared identity fields for deterministic
dedupe. Deferred until there's production evidence it's needed.

## Owner annotations

Each catalog row carries an owner-set `status` (applied / interviewing / rejected / …)
and free-text `notes`, edited inline on the task page (`POST /task/<name>/catalog/<id>/edit`,
auth + CSRF + task-ownership checked). These are your columns: a run refreshes the
agent-observed fields around them and can mark a row gone, but it can never overwrite what
you wrote. This is the light, generic form of status tracking — not an ATS; a fuller
pipeline (stages/reminders) would be a later, optional layer on top, never in the core.

## Testing

31 hermetic tests in `tests/test_catalog.py` cover the DAO, the lifecycle
(dedupe / gone-keep / revive / owner-preservation / first_seen-stability), the prompt
block (present only when enabled), the runner sidecar (upsert on success, skipped when
off, best-effort on failure, untouched on could_not_check), and the web routes (form
round-trip, annotation, cross-task guard, auth, render). The full suite stays green
(no regressions), and the whole flow was validated live end-to-end on the dev instance.

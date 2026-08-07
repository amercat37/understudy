import sqlite3

import pytest

from understudy import db
from understudy.db import FORBIDDEN_COLUMNS
from understudy.models import Finding, Run, RunStatus, SessionHealth, SessionState, Task, TaskMode


def _all_columns(db_path):
    conn = sqlite3.connect(db_path)
    cols = set()
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in conn.execute(f"PRAGMA table_info({table})"):
            cols.add(row[1].lower())
    conn.close()
    return cols


def test_schema_has_no_secret_columns(settings):
    cols = _all_columns(settings.db_path)
    assert cols  # sanity: schema created
    assert FORBIDDEN_COLUMNS.isdisjoint(cols), f"secret-shaped column present: {cols & FORBIDDEN_COLUMNS}"


def test_pending_action_lifecycle(settings, sample_task):
    from understudy.models import PendingAction, PendingActionStatus
    tid = db.upsert_task(settings.db_path, sample_task)
    aid = db.create_pending_action(settings.db_path, PendingAction(
        task_id=tid, run_id="r1", capability="calendar_write",
        description="Add 3 events", detail="…", irreversible=False))
    pend = db.list_pending_actions(settings.db_path, task_id=tid,
                                   status=PendingActionStatus.PENDING)
    assert len(pend) == 1 and pend[0].description == "Add 3 events"
    assert pend[0].irreversible is False
    # owner approves (atomic, only from pending)
    upd = db.decide_pending_action(settings.db_path, aid, PendingActionStatus.APPROVED)
    assert upd.status == PendingActionStatus.APPROVED and upd.decided_at
    # re-APPROVING an already-approved action does not apply -> None
    assert db.decide_pending_action(settings.db_path, aid, PendingActionStatus.APPROVED) is None
    # but the owner CAN still un-approve (decline) a not-yet-run APPROVED action
    dec = db.decide_pending_action(settings.db_path, aid, PendingActionStatus.DECLINED)
    assert dec.status == PendingActionStatus.DECLINED
    # a declined action can no longer be approved/declined
    assert db.decide_pending_action(settings.db_path, aid, PendingActionStatus.DECLINED) is None
    # a terminal execute outcome can still be recorded unconditionally
    done = db.decide_pending_action(settings.db_path, aid, PendingActionStatus.DONE)
    assert done.status == PendingActionStatus.DONE


def test_pending_action_params_roundtrip(settings, sample_task):
    from understudy.models import PendingAction
    tid = db.upsert_task(settings.db_path, sample_task)
    aid = db.create_pending_action(settings.db_path, PendingAction(
        task_id=tid, run_id="r", capability="email_send", description="Email Bob",
        params={"to": "bob@x.com", "subject": "Hi", "body": "hello"}))
    a = db.get_pending_action(settings.db_path, aid)
    assert a.params == {"to": "bob@x.com", "subject": "Hi", "body": "hello"}
    # a legacy/agent-less action has empty params, not None
    aid2 = db.create_pending_action(settings.db_path, PendingAction(
        task_id=tid, run_id="r", capability="calendar_write", description="Add event"))
    assert db.get_pending_action(settings.db_path, aid2).params == {}


def test_pending_action_cascades_on_task_delete(settings, sample_task):
    from understudy.models import PendingAction, PendingActionStatus
    tid = db.upsert_task(settings.db_path, sample_task)
    db.create_pending_action(settings.db_path, PendingAction(
        task_id=tid, run_id="r1", capability="web_write", description="Buy"))
    db.delete_task(settings.db_path, sample_task.name)
    assert db.list_pending_actions(settings.db_path, task_id=tid) == []


def test_upsert_task_records_initial_prompt_version(settings, sample_task):
    tid = db.upsert_task(settings.db_path, sample_task)
    versions = db.list_prompt_versions(settings.db_path, tid)
    assert len(versions) == 1
    assert versions[0].version == 1
    assert versions[0].author == "human"
    assert versions[0].reason == "initial"


def test_editing_prompt_appends_version(settings, sample_task):
    tid = db.upsert_task(settings.db_path, sample_task)
    edited = Task(**{**sample_task.__dict__, "prompt": "A different prompt entirely."})
    db.upsert_task(settings.db_path, edited)
    versions = db.list_prompt_versions(settings.db_path, tid)
    assert len(versions) == 2
    assert versions[0].version == 2  # newest first
    task = db.get_task(settings.db_path, sample_task.name)
    assert task.prompt_version == 2


def test_editing_schedule_only_does_not_add_version(settings, sample_task):
    tid = db.upsert_task(settings.db_path, sample_task)
    same_prompt = Task(**{**sample_task.__dict__, "schedule": "*/5 * * * *"})
    db.upsert_task(settings.db_path, same_prompt)
    assert len(db.list_prompt_versions(settings.db_path, tid)) == 1


def test_enable_disable_and_delete(settings, sample_task):
    db.upsert_task(settings.db_path, sample_task)
    db.set_task_enabled(settings.db_path, sample_task.name, False)
    assert db.get_task(settings.db_path, sample_task.name).enabled is False
    db.delete_task(settings.db_path, sample_task.name)
    assert db.get_task(settings.db_path, sample_task.name) is None


def test_runs_lifecycle(settings, synced_task):
    run = Run(task_id=synced_task.id, run_id="abc123", status=RunStatus.RUNNING)
    db.create_run(settings.db_path, run)
    run.status = RunStatus.OK
    run.summary = "done"
    run.new_findings = 2
    run.finished_at = "2026-01-01T00:00:00Z"
    db.finish_run(settings.db_path, run)
    got = db.get_run(settings.db_path, "abc123")
    assert got.status == RunStatus.OK
    assert got.new_findings == 2
    assert db.recent_runs(settings.db_path)[0].run_id == "abc123"


def test_findings_unique_by_task_and_key(settings, synced_task):
    f = Finding(task_id=synced_task.id, run_id="r1", key="item-42", title="A", fingerprint="fp1")
    db.upsert_finding(settings.db_path, f)
    f2 = Finding(task_id=synced_task.id, run_id="r2", key="item-42", title="A (updated)", fingerprint="fp2")
    db.upsert_finding(settings.db_path, f2)
    got = db.find_finding(settings.db_path, synced_task.id, "item-42")
    assert got.fingerprint == "fp2"
    assert got.title == "A (updated)"


def test_sessions_upsert(settings):
    db.upsert_session(settings.db_path, SessionHealth(site="ebay", state=SessionState.HEALTHY, last_ok="t"))
    db.upsert_session(settings.db_path, SessionHealth(site="ebay", state=SessionState.LOGGED_OUT))
    sessions = db.list_sessions(settings.db_path)
    assert len(sessions) == 1
    assert sessions[0].state == SessionState.LOGGED_OUT


def test_count_and_limit_observations(settings, synced_task):
    from understudy import ledger
    ledger.save_state(settings.db_path, synced_task.id,
                      [{"key": f"k{i}", "title": f"t{i}"} for i in range(10)])
    # the agent's reported set is authoritative — dropping to 6 prunes the other 4.
    keep6 = [{"key": f"k{i}", "title": f"t{i}"} for i in range(6)]
    ledger.save_state(settings.db_path, synced_task.id, keep6)
    assert db.count_observations(settings.db_path, synced_task.id, status="active") == 6
    assert db.count_observations(settings.db_path, synced_task.id) == 6   # pruned, not kept as 'removed'
    # bounded loads
    assert len(db.list_observations(settings.db_path, synced_task.id, active_only=True, limit=3)) == 3
    assert all(o.status == "active"
               for o in db.list_observations(settings.db_path, synced_task.id))


def test_delete_secret_bindings_removes_dangling_credential(settings, synced_task):
    """Deleting a vault secret must clear its per-task bindings so no task is left
    pointing at a credential that no longer exists (parity with assets/mcp)."""
    db.set_task_credentials(settings.db_path, synced_task.id, ["ebay-login", "gmail"])
    assert set(db.list_task_credentials(settings.db_path, synced_task.id)) == {"ebay-login", "gmail"}
    db.delete_secret_bindings(settings.db_path, "ebay-login")
    assert db.list_task_credentials(settings.db_path, synced_task.id) == ["gmail"]


def test_prune_deliverables_keeps_newest_n(settings, synced_task):
    """Retention keeps only the newest N deliverables per task; older rows are dropped."""
    from understudy.models import Deliverable
    for i in range(7):
        db.create_deliverable(settings.db_path, Deliverable(
            task_id=synced_task.id, run_id=f"run{i:02d}", name=f"f{i}.txt", content=f"c{i}"))
    retained = db.prune_deliverables(settings.db_path, synced_task.id, keep=3)
    remaining = db.list_deliverables(settings.db_path, synced_task.id, limit=100)
    assert len(remaining) == 3
    assert {d.name for d in remaining} == {"f6.txt", "f5.txt", "f4.txt"}   # newest (highest id) kept
    assert set(retained) == {"run06", "run05", "run04"}


def test_prune_deliverables_zero_keeps_all(settings, synced_task):
    """keep=0 disables pruning (keep everything) and returns every distinct run_id."""
    from understudy.models import Deliverable
    for i in range(4):
        db.create_deliverable(settings.db_path, Deliverable(
            task_id=synced_task.id, run_id=f"r{i}", name=f"f{i}.txt", content="x"))
    retained = db.prune_deliverables(settings.db_path, synced_task.id, keep=0)
    assert len(db.list_deliverables(settings.db_path, synced_task.id, limit=100)) == 4
    assert set(retained) == {"r0", "r1", "r2", "r3"}

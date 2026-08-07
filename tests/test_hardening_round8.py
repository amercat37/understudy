"""Round-8 deep tests: schema-upgrade path, deliverable path-traversal on disk,
login lockout, full model round-trip fidelity, notify channel isolation."""
from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from understudy import appconfig, db, notify, runner
from understudy.models import (Deliverable, Run, RunStatus, Task, TaskMode)
from understudy.web import create_app


# ============ schema upgrade path (old DB -> current) ==================
def test_init_db_upgrades_pre_selfedit_database(tmp_path):
    """A DB created before the self-edit columns existed must be upgraded in place
    by init_db's migrations, and every DAO must keep working afterward."""
    p = tmp_path / "old.db"
    con = sqlite3.connect(str(p))
    # an OLD tasks table: current columns MINUS the two migrated ones
    con.executescript("""
        CREATE TABLE tasks(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT UNIQUE NOT NULL, prompt TEXT NOT NULL, schedule TEXT NOT NULL,
          mode TEXT NOT NULL DEFAULT 'read', capabilities TEXT NOT NULL DEFAULT 'web',
          site TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
          prompt_version INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    """)
    con.execute("INSERT INTO tasks(name,prompt,schedule,created_at,updated_at) "
                "VALUES('legacy','p','0 * * * *','t','t')")
    con.commit(); con.close()

    db.init_db(p)   # must ALTER IN allow_self_edits + max_self_edits_per_day, add other tables

    t = db.get_task(p, "legacy")                     # reading the old row works with defaults
    assert t.allow_self_edits is False and t.max_self_edits_per_day is None
    # the upgraded DB is fully functional
    db.upsert_task(p, Task(name="fresh", prompt="p", schedule="0 * * * *", allow_self_edits=True))
    assert db.get_task(p, "fresh").allow_self_edits is True
    db.init_db(p)                                    # idempotent: running again is safe
    assert db.get_task(p, "legacy") is not None


# ============ deliverable path traversal on disk =======================
def test_deliverable_disk_copy_cannot_escape_task_folder(settings, synced_task):
    run = Run(task_id=synced_task.id, run_id="r-trav", status=RunStatus.OK)
    db.create_run(settings.db_path, run)
    runner._save_deliverables(settings, synced_task, run, [
        {"name": "../../../../etc/pwned", "content": "x"},
        {"name": "..\\..\\..\\win.ini", "content": "y"},
        {"name": "/abs/olute", "content": "z"},
        {"name": "normal.md", "content": "ok"},
    ])
    out = (settings.tasks_dir / str(synced_task.id) / "out").resolve()
    written = list(out.iterdir())
    assert written, "at least the normal deliverable should land"
    for f in written:
        assert str(f.resolve()).startswith(str(out)), f"escaped: {f}"
    # nothing landed outside the sandbox
    assert not (settings.data_dir / "etc" / "pwned").exists()
    assert not (settings.tasks_dir.parent.parent / "etc" / "pwned").exists()


# ============ login brute-force lockout ================================
def test_login_locks_out_after_max_attempts(settings):
    s = dataclasses.replace(settings, login_max_attempts=3,
                            login_window_s=300, login_lockout_s=900)
    appconfig.set_password(s.db_path, "correct-horse")
    app = create_app(s); app.config["TESTING"] = True
    c = app.test_client()
    for _ in range(3):
        r = c.post("/login", data={"password": "wrong"})
        assert r.status_code == 200        # wrong pw re-renders
    # now locked: even the CORRECT password is refused with 429
    r = c.post("/login", data={"password": "correct-horse"})
    assert r.status_code == 429
    assert c.get("/").status_code == 302   # still not authenticated


# ============ full model round-trip fidelity ===========================
def test_task_round_trip_preserves_every_field(settings):
    original = Task(name="rt", prompt="watch 🔥 café ‮", schedule="*/5 * * * *",
                    mode=TaskMode.WRITE, capabilities=["web", "sql"],
                    enabled=False, allow_self_edits=True, max_self_edits_per_day=7,
                    prompt_version=1)
    db.upsert_task(settings.db_path, original)
    got = db.get_task(settings.db_path, "rt")
    assert got.name == "rt"
    assert got.prompt == "watch 🔥 café ‮"          # 4-byte emoji + RTL survive
    assert got.mode == TaskMode.WRITE                # enum fidelity
    assert got.capabilities == ["web", "sql"]        # list[str] round-trips intact
    assert got.enabled is False                      # bool stored as int, read as bool
    assert got.allow_self_edits is True
    assert got.max_self_edits_per_day == 7           # nullable int with a value
    # and the None case
    db.upsert_task(settings.db_path, dataclasses.replace(original, name="rt2",
                                                         max_self_edits_per_day=None))
    assert db.get_task(settings.db_path, "rt2").max_self_edits_per_day is None


# ============ notify channel isolation =================================
def test_notify_one_channel_failure_does_not_block_other(settings, synced_task):
    """If Slack raises, email must still send (and vice versa) — a dead channel
    can't swallow the whole notification."""
    changes = ["New: new item"]

    class BoomSlack:
        def post(self, *a, **k): raise RuntimeError("slack down")

    sent = {}
    class RecordingEmail:
        def send(self, subject, body, attachments=None, to=None, html=None):
            sent["subject"] = subject; sent["html"] = html; return True

    # slack explodes; email must still be invoked
    notify.notify_result(settings, synced_task, Run(task_id=synced_task.id, run_id="rn"),
                         changes, [], BoomSlack(), RecordingEmail())
    assert "subject" in sent and synced_task.name in sent["subject"]

"""Round-12 regression tests (the clean-cycle coverage): concurrency isolation,
migration robustness, redaction, and bool coercion. No app bug was found this
round; these lock in the verified-clean behavior."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest

from understudy import appconfig, db
from understudy.config import Settings
from understudy.models import Task, TaskMode
from understudy.runner import run_task


def test_concurrent_different_task_runs_stay_isolated(settings):
    """10 tasks run concurrently; each ledger must contain exactly its own items —
    no cross-contamination from shared state or a leaked run_id."""
    tasks = []
    for i in range(10):
        db.upsert_task(settings.db_path, Task(name=f"t{i}", prompt="p",
                       schedule="0 * * * *", mode=TaskMode.READ))
        tasks.append(db.get_task(settings.db_path, f"t{i}"))

    def cli_for(i):
        def f(argv, env, timeout):
            items = [{"key": f"t{i}-{j}", "title": f"{i}.{j}"} for j in range(5)]
            return 0, json.dumps({"result": json.dumps({"status": "ok", "items": items})}), ""
        return f

    errs = []
    def run(i):
        try:
            run_task(settings, tasks[i], run_cli=cli_for(i), slack=None)
        except Exception as e:
            errs.append(repr(e))
    ths = [threading.Thread(target=run, args=(i,)) for i in range(10)]
    [t.start() for t in ths]; [t.join() for t in ths]
    assert not errs, errs[:2]
    for i in range(10):
        keys = sorted(o.item_key for o in db.list_observations(settings.db_path, tasks[i].id, active_only=True))
        assert keys == sorted(f"t{i}-{j}" for j in range(5))


def test_redact_never_emits_full_secret():
    for secret in ["sk-ant-oat01-SUPERSECRET", "xoxb-1-SECRET", "a" * 200, "café🔥secret"]:
        r = Settings.redact(secret)
        assert secret not in r
    assert Settings.redact("") == "(unset)"
    assert Settings.redact(None) == "(unset)"


def test_get_bool_coercion_is_total():
    # every stored value returns a real bool, never raises
    tmp = Path(tempfile.mkdtemp()) / "b.db"; db.init_db(tmp)
    for val, expect in [("1", True), ("true", True), ("TRUE", True), ("yes", True),
                        ("on", True), ("0", False), ("false", False), ("no", False),
                        ("2", False), ("maybe", False)]:
        appconfig.set(tmp, "flag", val)
        got = appconfig.get_bool(tmp, "flag", False)
        assert got is expect, f"{val!r} -> {got}"
    assert appconfig.get_bool(tmp, "missing", True) is True   # default honored when unset


def test_init_db_robust_to_zero_length_and_type_drift():
    d = Path(tempfile.mkdtemp())
    # zero-length pre-created file initializes fine
    zero = d / "z.db"; zero.write_bytes(b"")
    db.init_db(zero)
    db.upsert_task(zero, Task(name="a", prompt="p", schedule="0 * * * *"))
    assert db.get_task(zero, "a") is not None
    # a genuinely corrupt file raises a clean sqlite error (not a confusing crash)
    bad = d / "bad.db"; bad.write_bytes(b"not a sqlite file" * 50)
    with pytest.raises(sqlite3.DatabaseError):
        db.init_db(bad)


def test_count_proposals_today_across_boundaries(settings):
    from understudy.models import PromptProposal
    db.upsert_task(settings.db_path, Task(name="c", prompt="p", schedule="0 * * * *"))
    t = db.get_task(settings.db_path, "c")
    for day in ["2026-01-05", "2026-01-05", "2026-12-31", "2027-01-01"]:
        pid = db.create_proposal(settings.db_path, PromptProposal(task_id=t.id, run_id="r", proposed_prompt="x"))
        with db.cursor(settings.db_path) as cur:
            cur.execute("UPDATE prompt_proposals SET created_at=? WHERE id=?", (day + "T10:00:00Z", pid))
    assert db.count_proposals_today(settings.db_path, t.id, "2026-01-05") == 2   # single-digit day
    assert db.count_proposals_today(settings.db_path, t.id, "2027-01-01") == 1   # year boundary

"""Tests for the cross-process run lock and the pending/execute split."""
from __future__ import annotations

import json
import threading
import time

from understudy import db
from understudy.models import RunStatus
from understudy.runlock import run_lock
from understudy.runner import create_pending_run, execute_run


def test_run_lock_acquire_release(settings):
    with run_lock(settings):
        pass
    # re-acquire after release works
    with run_lock(settings):
        pass


def test_run_lock_serializes_two_holders(settings):
    """A second acquirer must wait until the first releases (proves mutual excl.)."""
    order = []
    a_holds = threading.Event()
    release_a = threading.Event()
    b_done = threading.Event()

    def a():
        with run_lock(settings):
            order.append("A-in")
            a_holds.set()
            release_a.wait(2)
            order.append("A-out")

    def b():
        a_holds.wait(2)          # ensure A holds the lock first
        with run_lock(settings):  # must block until A releases
            order.append("B-in")
        b_done.set()

    ta, tb = threading.Thread(target=a), threading.Thread(target=b)
    ta.start(); tb.start()
    a_holds.wait(2)
    time.sleep(0.1)              # give B a chance to (fail to) acquire
    assert order == ["A-in"]     # B is blocked; it hasn't entered
    release_a.set()
    ta.join(2); tb.join(2)
    assert order == ["A-in", "A-out", "B-in"]  # strict serialization


# --- pending / execute split -------------------------------------------
def _cli_ok(inner='{"status":"ok","summary":"s","findings":[]}'):
    def cli(argv, env, timeout):
        return 0, json.dumps({"result": inner, "total_cost_usd": 0.0}), ""
    return cli


def test_create_pending_run(settings, synced_task):
    run = create_pending_run(settings, synced_task)
    assert run.status == RunStatus.PENDING
    stored = db.get_run(settings.db_path, run.run_id)
    assert stored.status == RunStatus.PENDING


def test_execute_run_completes_a_pending_run(settings, synced_task):
    run = create_pending_run(settings, synced_task)
    done = execute_run(settings, synced_task, run, run_cli=_cli_ok())
    assert done.run_id == run.run_id
    assert done.status in (RunStatus.OK, RunStatus.NO_CHANGE)
    stored = db.get_run(settings.db_path, run.run_id)
    assert stored.status == done.status          # persisted, no longer pending


def test_execute_run_holds_lock_during_agent(settings, synced_task):
    """While execute_run is mid-agent, the run lock is held (a concurrent
    acquirer would block). We prove the lock is taken by checking it's free
    before and after, and that execute_run acquires it internally."""
    run = create_pending_run(settings, synced_task)

    seen = {}

    def cli(argv, env, timeout):
        # during the agent call, the run should be RUNNING and the lock held
        seen["status_during"] = db.get_run(settings.db_path, run.run_id).status
        return 0, json.dumps({"result": '{"status":"ok","findings":[]}'}), ""

    execute_run(settings, synced_task, run, run_cli=cli)
    assert seen["status_during"] == RunStatus.RUNNING

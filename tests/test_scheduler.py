"""Tests for the scheduler's DB reconcile — tasks added/edited/deleted in the
dashboard must start/stop firing without restarting the scheduler process."""
from __future__ import annotations

import dataclasses

from apscheduler.schedulers.background import BackgroundScheduler

from understudy import db, scheduler


def _sched(settings):
    # not started — add_job/get_job/remove_job all work on a stopped scheduler
    return BackgroundScheduler(timezone=settings.timezone)


def test_build_scheduler_has_reconcile_job(settings):
    s = scheduler.build_scheduler(settings)
    assert any(j.id == "_reconcile" for j in s.get_jobs())


def test_reconcile_adds_new_task(settings, sample_task):
    s = _sched(settings)
    state: dict = {}
    scheduler.reconcile_jobs(s, settings, None, state)
    assert state == {}                                   # nothing yet
    db.upsert_task(settings.db_path, sample_task)
    scheduler.reconcile_jobs(s, settings, None, state)
    assert sample_task.name in state
    assert s.get_job(sample_task.name) is not None       # now scheduled


def test_reconcile_reschedules_on_cron_change(settings, synced_task):
    s = _sched(settings)
    state: dict = {}
    scheduler.reconcile_jobs(s, settings, None, state)
    assert state[synced_task.name] == synced_task.schedule
    changed = dataclasses.replace(db.get_task(settings.db_path, synced_task.name),
                                  schedule="*/5 * * * *")
    db.upsert_task(settings.db_path, changed)
    scheduler.reconcile_jobs(s, settings, None, state)
    assert state[synced_task.name] == "*/5 * * * *"      # picked up the new cron


def test_reconcile_removes_deleted_task(settings, synced_task):
    s = _sched(settings)
    state: dict = {}
    scheduler.reconcile_jobs(s, settings, None, state)
    assert synced_task.name in state
    db.delete_task(settings.db_path, synced_task.name)
    scheduler.reconcile_jobs(s, settings, None, state)
    assert synced_task.name not in state
    assert s.get_job(synced_task.name) is None           # unscheduled


def test_reconcile_survives_one_bad_cron(settings):
    """A task with an invalid cron must not stop the others from scheduling."""
    import sqlite3
    from understudy.models import Task, TaskMode
    db.upsert_task(settings.db_path, Task(name="good", prompt="p", schedule="0 * * * *", mode=TaskMode.READ))
    db.upsert_task(settings.db_path, Task(name="bad", prompt="p", schedule="0 * * * *", mode=TaskMode.READ))
    # corrupt one task's cron directly in the DB (bypasses web validation)
    con = sqlite3.connect(str(settings.db_path))
    con.execute("UPDATE tasks SET schedule='not a cron' WHERE name='bad'"); con.commit()
    s = _sched(settings)
    state: dict = {}
    scheduler.reconcile_jobs(s, settings, None, state)   # must not raise
    assert "good" in state and s.get_job("good") is not None
    # the bad task is NOT scheduled (its cron is invalid) but the attempt IS recorded
    # in state, so reconcile won't re-try and re-log it on every cycle forever (S1).
    assert s.get_job("bad") is None
    assert state.get("bad") == "not a cron"


def test_reconcile_ignores_reserved_name(settings):
    """A task named '_reconcile' must not clobber the internal reconcile job."""
    from understudy.models import Task, TaskMode
    db.upsert_task(settings.db_path, Task(name="_reconcile", prompt="p",
                                          schedule="0 * * * *", mode=TaskMode.READ))
    s = _sched(settings)
    state: dict = {}
    scheduler.reconcile_jobs(s, settings, None, state)
    assert "_reconcile" not in state
    assert s.get_job("_reconcile") is None          # not scheduled as a task job


def test_reconcile_removes_disabled_task(settings, synced_task):
    s = _sched(settings)
    state: dict = {}
    scheduler.reconcile_jobs(s, settings, None, state)
    db.set_task_enabled(settings.db_path, synced_task.name, False)
    scheduler.reconcile_jobs(s, settings, None, state)
    assert synced_task.name not in state


def test_bad_cron_is_recorded_and_not_retried_every_cycle(settings):
    """An invalid cron that somehow reaches the DB must not make reconcile_jobs
    re-attempt (and re-log an error) on every pass — the attempt is recorded in
    state so it only retries once the operator changes the schedule."""
    from understudy.models import Task
    # bypass the web-layer cron validation by inserting a task with a bad cron
    db.upsert_task(settings.db_path, Task(name="bad", prompt="p", schedule="not a cron"))
    s = _sched(settings)
    state: dict = {}
    calls = {"n": 0}
    real_add = scheduler._add_job

    def counting_add(*a, **k):
        calls["n"] += 1
        return real_add(*a, **k)

    scheduler._add_job = counting_add
    try:
        scheduler.reconcile_jobs(s, settings, None, state)
        scheduler.reconcile_jobs(s, settings, None, state)   # second pass
        scheduler.reconcile_jobs(s, settings, None, state)   # third pass
    finally:
        scheduler._add_job = real_add
    # attempted exactly once (recorded in state), not once per pass
    assert calls["n"] == 1
    assert state.get("bad") == "not a cron"


def test_day_name_cron_fires_on_intended_weekdays():
    """Regression guard: APScheduler's from_crontab reads a NUMERIC day-of-week as
    0=Monday (not standard cron's 0=Sunday), which silently shifts weekday schedules by
    a day. Weekday task schedules therefore use day NAMES, which resolve unambiguously.
    This locks that in so the schedules can't drift again."""
    import datetime
    from apscheduler.triggers.cron import CronTrigger
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/New_York")
    except Exception:
        tz = None

    def weekdays(cron, n=6):
        t = CronTrigger.from_crontab(cron, timezone=tz)
        out, prev = [], datetime.datetime(2026, 8, 1, 0, 0, tzinfo=tz)
        for _ in range(n):
            nxt = t.get_next_fire_time(None, prev)
            out.append(nxt.strftime("%a"))
            prev = nxt + datetime.timedelta(seconds=1)
        return set(out)

    # the day-NAME schedules we actually run resolve to the intended days:
    assert weekdays("0 7 * * mon,thu") == {"Mon", "Thu"}
    assert weekdays("0 7 * * tue,wed,fri") == {"Tue", "Wed", "Fri"}
    # and the NUMERIC form is the buggy one we must NOT use (documents the gotcha):
    assert weekdays("0 7 * * 1,4") != {"Mon", "Thu"}

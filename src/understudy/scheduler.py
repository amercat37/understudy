"""Understudy — the scheduler.

Reads enabled tasks from the database and fires each on its cron schedule with a
shared Slack client. One misbehaving task can't take down the loop — `run_task`
swallows and records its own errors, and the scheduler runs jobs
non-concurrently per task (``max_instances=1``) so a slow run doesn't stack up.

The scheduler runs as its own process (separate from the dashboard), so it can't
be told directly when you add/edit/delete a task in the web UI. Instead a periodic
**reconcile** job re-syncs APScheduler's jobs against the database, so a task
created or rescheduled from the dashboard starts firing within
``scheduler_reload_s`` seconds — no restart needed. Editing an existing job's
prompt/pause takes effect immediately, because ``_job`` re-reads the task on fire.

Uses APScheduler's ``CronTrigger.from_crontab`` for standard 5-field cron.
"""
from __future__ import annotations

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from . import db
from .config import Settings
from .logging_setup import get_logger
from .runner import run_task
from .slack import SlackClient, make_slack

log = get_logger("scheduler")

_RECONCILE_ID = "_reconcile"


def _add_job(sched, settings: Settings, slack, task) -> None:
    trigger = CronTrigger.from_crontab(task.schedule, timezone=settings.timezone)

    def _job(task_name=task.name):
        # Re-read the task each fire so edits/pauses take effect without a restart.
        fresh = db.get_task(settings.db_path, task_name)
        if not fresh or not fresh.enabled:
            log.info("skipping %s (missing or disabled)", task_name)
            return
        run_task(settings, fresh, slack=slack)

    sched.add_job(_job, trigger=trigger, id=task.name, name=task.name,
                  max_instances=1, coalesce=True, misfire_grace_time=300,
                  replace_existing=True)


def reconcile_jobs(sched, settings: Settings, slack, state: dict) -> None:
    """Sync scheduler jobs to the DB: add new tasks, drop deleted/disabled ones,
    and re-add any whose cron changed. `state` maps task_name -> schedule string."""
    tasks = {t.name: t for t in db.list_tasks(settings.db_path, enabled_only=True)}
    for name in list(state):                       # removed or disabled
        if name not in tasks:
            try:
                sched.remove_job(name)
            except Exception:  # pragma: no cover - already gone
                pass
            del state[name]
            log.info("unscheduled task=%s", name)
    for name, task in tasks.items():               # new or rescheduled
        if name == _RECONCILE_ID:                   # reserved for the internal job
            log.warning("ignoring task named %r (reserved)", name)
            continue
        if state.get(name) != task.schedule:
            try:
                _add_job(sched, settings, slack, task)
                log.info("scheduled task=%s cron=%r", name, task.schedule)
            except Exception as exc:               # one bad cron can't stall the rest
                log.error("could not schedule task=%s cron=%r: %s", name, task.schedule, exc)
            # Record the attempt either way: on failure this stops the reconcile pass
            # from re-trying (and re-logging) every cycle forever — it only retries
            # once the operator changes the cron (state value differs again).
            state[name] = task.schedule


def build_scheduler(settings: Settings, slack: SlackClient | None = None) -> BlockingScheduler:
    slack = slack or make_slack(settings)
    sched = BlockingScheduler(timezone=settings.timezone)
    state: dict = {}
    reconcile_jobs(sched, settings, slack, state)
    if not state:
        log.warning("no enabled tasks found in %s — scheduler idle until one is added",
                    settings.db_path)
    # Periodic re-sync so dashboard task changes apply without restarting the process.
    sched.add_job(lambda: reconcile_jobs(sched, settings, slack, state),
                  trigger="interval", seconds=max(15, settings.scheduler_reload_s),
                  id=_RECONCILE_ID, max_instances=1, coalesce=True)
    return sched


def run_forever(settings: Settings, slack: SlackClient | None = None) -> None:
    sched = build_scheduler(settings, slack)
    log.info("Understudy scheduler starting (mode=%s, tz=%s, reload=%ss)",
             settings.safety_mode, settings.timezone, settings.scheduler_reload_s)
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):  # pragma: no cover
        log.info("scheduler stopping")

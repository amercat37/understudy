"""Understudy — control-plane operations.

The verbs for managing Understudy itself: list/pause/resume/delete tasks, run a
task now, read recent runs. These are pure-ish wrappers over the DB and runner,
returning plain dicts so they can back both the MCP control server (so you can
manage tasks by talking to Claude) and the CLI. Keeping them here means one
tested implementation, two front doors.

None of these touch an external service — they manage Understudy's own task list
and local runs, which is safe even in read-only mode.
"""
from __future__ import annotations

from .config import Settings
from . import db
from .models import PendingActionStatus
from .runner import run_task, create_pending_run, execute_run
from .slack import make_slack


def list_tasks(settings: Settings) -> list[dict]:
    out = []
    for t in db.list_tasks(settings.db_path):
        last = db.recent_runs(settings.db_path, limit=1, task_id=t.id)
        out.append({
            "name": t.name,
            "schedule": t.schedule,
            "mode": t.mode.value,
            "enabled": t.enabled,
            "capabilities": t.capabilities,
            "prompt_version": t.prompt_version,
            "last_run": last[0].status.value if last else None,
        })
    return out


def pause(settings: Settings, name: str) -> dict:
    if not db.get_task(settings.db_path, name):
        return {"ok": False, "error": f"no such task {name!r}"}
    db.set_task_enabled(settings.db_path, name, False)
    return {"ok": True, "name": name, "enabled": False}


def resume(settings: Settings, name: str) -> dict:
    if not db.get_task(settings.db_path, name):
        return {"ok": False, "error": f"no such task {name!r}"}
    db.set_task_enabled(settings.db_path, name, True)
    return {"ok": True, "name": name, "enabled": True}


def pause_all(settings: Settings) -> list[str]:
    """Pause every currently-enabled task; return the names paused.

    Used by the noVNC login helper to stop scheduled runs from colliding with
    the interactive browser on the shared profile. The caller resumes exactly
    these names when the login is done — tasks you'd already paused stay paused.
    """
    names = []
    for t in db.list_tasks(settings.db_path, enabled_only=True):
        db.set_task_enabled(settings.db_path, t.name, False)
        names.append(t.name)
    return names


def delete(settings: Settings, name: str) -> dict:
    if not db.get_task(settings.db_path, name):
        return {"ok": False, "error": f"no such task {name!r}"}
    db.delete_task(settings.db_path, name)
    return {"ok": True, "name": name, "deleted": True}


def run_now(settings: Settings, name: str) -> dict:
    task = db.get_task(settings.db_path, name)
    if not task:
        return {"ok": False, "error": f"no such task {name!r}"}
    run = run_task(settings, task, slack=make_slack(settings))
    return {
        "ok": True,
        "run_id": run.run_id,
        "status": run.status.value,
        "new_findings": run.new_findings,
        "summary": run.summary,
        "duration_s": run.duration_s,
    }


def run_approved(settings: Settings, name: str) -> dict:
    """Carry out a task's APPROVED pending actions in one execute run — the deliberate
    second step of confirm-before-irreversible. Synchronous and process-agnostic (no
    Flask executor), so the Slack listener can trigger it. Serializes with every other
    run via the shared run lock inside ``execute_run``. Returns a plain result dict;
    no-op (ok=False, count=0) when nothing is approved."""
    task = db.get_task(settings.db_path, name)
    if not task:
        return {"ok": False, "error": f"no such task {name!r}", "count": 0}
    approved = db.list_pending_actions(settings.db_path, task_id=task.id,
                                       status=PendingActionStatus.APPROVED)
    if not approved:
        return {"ok": False, "error": "no approved actions to run", "count": 0}
    run = create_pending_run(settings, task)
    run = execute_run(settings, task, run, slack=make_slack(settings), run_approved=True)
    return {
        "ok": True,
        "run_id": run.run_id,
        "status": run.status.value,
        "summary": run.summary,
        "count": len(approved),
    }


def recent_runs(settings: Settings, limit: int = 20) -> list[dict]:
    return [
        {
            "run_id": r.run_id,
            "task_id": r.task_id,
            "status": r.status.value,
            "started_at": r.started_at,
            "new_findings": r.new_findings,
            "summary": r.summary,
        }
        for r in db.recent_runs(settings.db_path, limit=limit)
    ]

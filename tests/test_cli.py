"""Tests for the command-line entry point — argument routing, exit codes, dispatch.

The long-running services (schedule/serve/mcp/slack) are covered only at the routing
layer (build_parser wires the right fn); we never actually start a server."""
from __future__ import annotations

import json

import pytest

from understudy import cli, db


# --- parser wiring: every subcommand routes to its handler ------------------------

def test_build_parser_routes_each_subcommand():
    p = cli.build_parser()
    cases = {
        "doctor": cli.cmd_doctor, "run-all": cli.cmd_run_all, "schedule": cli.cmd_schedule,
        "serve": cli.cmd_serve, "mcp": cli.cmd_mcp, "slack": cli.cmd_slack,
        "status": cli.cmd_status, "pause-all": cli.cmd_pause_all,
    }
    for cmd, fn in cases.items():
        assert p.parse_args([cmd]).fn is fn
    assert p.parse_args(["run", "T"]).fn is cli.cmd_run and p.parse_args(["run", "T"]).name == "T"
    assert p.parse_args(["resume", "a", "b"]).names == ["a", "b"]


def test_parser_requires_a_subcommand():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args([])


# --- doctor: exit code reflects config health -------------------------------------

def test_doctor_returns_1_when_problems(settings, monkeypatch, capsys):
    monkeypatch.setattr("understudy.resolve.status",
                        lambda s: {"claude_configured": False, "slack_configured": True, "read_only": True})
    assert cli.cmd_doctor(settings, None) == 1
    assert "cannot run" in capsys.readouterr().out


def test_doctor_returns_0_when_all_good(settings, monkeypatch, capsys):
    monkeypatch.setattr("understudy.resolve.status",
                        lambda s: {"claude_configured": True, "slack_configured": True, "read_only": True})
    assert cli.cmd_doctor(settings, None) == 0
    assert "all good" in capsys.readouterr().out


# --- run / run-all --------------------------------------------------------------

def test_run_unknown_task_returns_2(settings, capsys):
    class A: name = "nope"
    assert cli.cmd_run(settings, A()) == 2
    assert "No such task" in capsys.readouterr().out


def test_run_existing_task_prints_result(settings, synced_task, monkeypatch, capsys):
    from understudy.models import Run, RunStatus
    fake = Run(task_id=synced_task.id, run_id="rid9", status=RunStatus.NO_CHANGE,
               new_findings=0, summary="nothing new")
    monkeypatch.setattr("understudy.runner.run_task", lambda s, t, slack=None: fake)
    monkeypatch.setattr("understudy.slack.make_slack", lambda s: None)

    class A: name = synced_task.name
    assert cli.cmd_run(settings, A()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["run_id"] == "rid9" and out["status"] == "no_change"


def test_run_all_with_no_tasks_returns_0(settings, capsys):
    assert cli.cmd_run_all(settings, None) == 0
    assert "No enabled tasks" in capsys.readouterr().out


def test_run_all_runs_each_enabled_task(settings, synced_task, monkeypatch, capsys):
    from understudy.models import Run, RunStatus
    calls = []
    monkeypatch.setattr("understudy.slack.make_slack", lambda s: None)
    monkeypatch.setattr("understudy.runner.run_task",
                        lambda s, t, slack=None: calls.append(t.name) or
                        Run(task_id=t.id, run_id="r", status=RunStatus.OK, new_findings=1))
    assert cli.cmd_run_all(settings, None) == 0
    assert calls == [synced_task.name]
    assert synced_task.name in capsys.readouterr().out


# --- status / pause / resume ------------------------------------------------------

def test_status_prints_json(settings, monkeypatch, capsys):
    monkeypatch.setattr("understudy.resolve.status", lambda s: {"read_only": True})
    assert cli.cmd_status(settings, None) == 0
    assert json.loads(capsys.readouterr().out) == {"read_only": True}


def test_pause_all_prints_paused_names(settings, monkeypatch, capsys):
    monkeypatch.setattr("understudy.control.pause_all", lambda s: ["t1", "t2"])
    assert cli.cmd_pause_all(settings, None) == 0
    assert capsys.readouterr().out.split() == ["t1", "t2"]


def test_resume_reports_errors_to_stderr(settings, monkeypatch, capsys):
    monkeypatch.setattr("understudy.control.resume",
                        lambda s, name: {"ok": False, "error": f"no such task {name}"})
    class A: names = ["ghost"]
    assert cli.cmd_resume(settings, A()) == 0
    assert "no such task ghost" in capsys.readouterr().err


# --- main(): bootstrap + dispatch end to end --------------------------------------

def test_main_dispatches_to_handler(settings, monkeypatch):
    monkeypatch.setattr(cli, "_bootstrap", lambda role="": settings)
    monkeypatch.setattr("understudy.resolve.status", lambda s: {"read_only": True})
    assert cli.main(["status"]) == 0


def test_main_routes_run_and_forwards_the_name(settings, monkeypatch, capsys):
    """main() parses argv, bootstraps, and dispatches — a `run` for a missing task must
    reach cmd_run (which returns 2), proving the whole parse→dispatch path end to end."""
    monkeypatch.setattr(cli, "_bootstrap", lambda role="": settings)
    assert cli.main(["run", "ghost-task"]) == 2
    assert "No such task 'ghost-task'" in capsys.readouterr().out

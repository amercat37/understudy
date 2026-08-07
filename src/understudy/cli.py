"""Understudy — command-line entry point.

Subcommands:
  understudy doctor    Check config + credentials without running anything.
  understudy run NAME  Run one task once, now.
  understudy run-all   Run every enabled task once (useful for a first test).
  understudy schedule  Start the scheduler (the long-running service).
  understudy serve     Start the localhost dashboard.
  understudy mcp       Start the MCP control server on stdio.
  understudy slack     Start the interactive Slack listener (Socket Mode).
  understudy status    Print a non-secret status snapshot.

`schedule` is what the container runs by default; `serve` runs alongside it.
"""
from __future__ import annotations

import argparse
import json
import sys

from .config import Settings
from .logging_setup import get_logger, setup_logging
from . import appconfig, db

log = get_logger("cli")


def _bootstrap(role: str = "") -> Settings:
    settings = Settings.load()
    settings.ensure_dirs()
    setup_logging(settings, role=role)  # per-process log file (avoids shared-file rotation corruption)
    db.init_db(settings.db_path)
    appconfig.seed_defaults(settings.db_path, settings)  # one-time seed from env; DB is authoritative after
    return settings


def cmd_doctor(settings: Settings, _args) -> int:
    from . import resolve
    s = resolve.status(settings)  # effective values: vault/DB over env
    print("Understudy doctor\n" + "-" * 40)
    for k, v in s.items():
        print(f"{k:>18}: {v}")
    problems = []
    if not s.get("claude_configured"):
        problems.append("Claude token is not set — the agent cannot run. Add it in Settings.")
    if not s.get("slack_configured"):
        problems.append("Slack bot token/channel not set — notifications will be skipped.")
    if not s.get("read_only"):
        problems.append("Safety mode is read_write — write tasks are ALLOWED. Be sure.")
    print("-" * 40)
    if problems:
        for p in problems:
            print(f"  ! {p}")
        return 1
    print("  all good.")
    return 0


def cmd_run(settings: Settings, args) -> int:
    from .runner import run_task
    from .slack import make_slack
    task = db.get_task(settings.db_path, args.name)
    if not task:
        print(f"No such task {args.name!r}. Add it in the dashboard (Tasks tab).")
        return 2
    run = run_task(settings, task, slack=make_slack(settings))
    print(json.dumps({"run_id": run.run_id, "status": run.status.value,
                      "new_findings": run.new_findings, "summary": run.summary}, indent=2))
    return 0


def cmd_run_all(settings: Settings, _args) -> int:
    from .runner import run_task
    from .slack import make_slack
    slack = make_slack(settings)
    tasks = db.list_tasks(settings.db_path, enabled_only=True)
    if not tasks:
        print("No enabled tasks. Add one in the dashboard (Tasks tab).")
        return 0
    for t in tasks:
        run = run_task(settings, t, slack=slack)
        print(f"  {t.name}: {run.status.value} ({run.new_findings} new)")
    return 0


def cmd_schedule(settings: Settings, _args) -> int:
    from .scheduler import run_forever
    run_forever(settings)
    return 0


def cmd_serve(settings: Settings, _args) -> int:
    from .web import serve
    serve(settings)
    return 0


def cmd_mcp(settings: Settings, _args) -> int:
    from .mcp_server import serve_stdio
    serve_stdio(settings)
    return 0


def cmd_slack(settings: Settings, _args) -> int:
    from .slackbot import run_listener
    run_listener(settings)  # self-guards: no-op if interactive Slack isn't configured
    return 0


def cmd_status(settings: Settings, _args) -> int:
    from . import resolve
    print(json.dumps(resolve.status(settings), indent=2))
    return 0


def cmd_pause_all(settings: Settings, _args) -> int:
    from . import control
    for name in control.pause_all(settings):
        print(name)  # one per line, so login.sh can capture and resume them
    return 0


def cmd_resume(settings: Settings, args) -> int:
    from . import control
    for name in args.names:
        res = control.resume(settings, name)
        if not res.get("ok"):
            print(f"  ! {res.get('error')}", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="understudy", description="Understudy — read-only watcher agent.")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="check config + credentials").set_defaults(fn=cmd_doctor)
    r = sub.add_parser("run", help="run one task now")
    r.add_argument("name")
    r.set_defaults(fn=cmd_run)
    sub.add_parser("run-all", help="run all enabled tasks once").set_defaults(fn=cmd_run_all)
    sub.add_parser("schedule", help="start the scheduler (long-running)").set_defaults(fn=cmd_schedule)
    sub.add_parser("serve", help="start the localhost dashboard").set_defaults(fn=cmd_serve)
    sub.add_parser("mcp", help="start the MCP control server (stdio)").set_defaults(fn=cmd_mcp)
    sub.add_parser("slack", help="start the interactive Slack listener (Socket Mode)").set_defaults(fn=cmd_slack)
    sub.add_parser("status", help="print non-secret status").set_defaults(fn=cmd_status)
    sub.add_parser("pause-all", help="pause all enabled tasks (used during login)").set_defaults(fn=cmd_pause_all)
    rr = sub.add_parser("resume", help="resume one or more tasks by name")
    rr.add_argument("names", nargs="+")
    rr.set_defaults(fn=cmd_resume)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = _bootstrap(role=args.command or "")  # separate log file per process
    return args.fn(settings, args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

"""Understudy — "chat about a task".

This is the one place a *stateful conversation* legitimately belongs (the
scheduled runs stay stateless one-shots). You ask questions about a task — "what
are you monitoring?", "has anything disappeared?", "should I watch SE10 too?",
"what am I missing?" — and it answers from the task's live context: its config,
its **ledger** (current watched items + what changed), its bound assets, and
recent runs.

The app owns the conversation history (in `chat_messages`); each turn is a fresh
`claude -p` call fed that history + the assembled context. So it's conversational
without carrying an unbounded session — consistent with "the app keeps the
ledger, Claude reasons per call". The subprocess is injected for tests.
"""
from __future__ import annotations

import os
import subprocess
from typing import Callable

from . import db
from .agent import agent_env
from .config import Settings
from .logging_setup import get_logger
from .models import ChatMessage

log = get_logger("chat")

RunCli = Callable[[list[str], dict, int], "tuple[int, str, str]"]

_SYSTEM = """You are Understudy's assistant, chatting with the owner ABOUT one of their
watch tasks. You are advisory and read-only: you can explain what the task does,
reason over its current state, and SUGGEST changes — but you take no action and
change nothing. If you recommend changing what the task watches, say so plainly so
they can update the prompt themselves. Be concise and specific.

Here is the task's current context:
"""


def _default_run_cli(argv, env, timeout):
    proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def build_context(settings: Settings, task) -> str:
    """Assemble the task's live state into a compact context block."""
    lines = [
        f"TASK: {task.name} (mode={task.mode.value}, "
        f"schedule={task.schedule!r}, {'enabled' if task.enabled else 'paused'})",
        f"PROMPT:\n{task.prompt}",
    ]
    # Bounded loads: a long-lived task can track many items; pull only the count +
    # the samples we render, not the whole set into memory every chat turn. Under
    # Model B the app stores only the CURRENT set (the agent judges what's gone and
    # reports it per-run), so there is no retained "removed" list to show here.
    active_count = db.count_observations(settings.db_path, task.id, status="active")
    active = db.list_observations(settings.db_path, task.id, active_only=True, limit=40)
    lines.append(f"\nWATCHING: {active_count} item(s) currently tracked.")
    for o in active:
        lines.append(f"  • {o.title or o.item_key} {o.attributes or ''}".rstrip())
    assets = db.list_task_assets(settings.db_path, task.id)
    if assets:
        lines.append("BOUND ASSETS: " + ", ".join(assets))
    # For a tracked-fields watch, feed the journaled trail so chat can discuss TRENDS
    # ("how has the price moved?"), not just the current value. Bounded, newest-first.
    if task.tracked_fields:
        hist = db.list_field_history(settings.db_path, task.id, limit=24)
        if hist:
            lines.append("TRACKED-FIELD HISTORY (newest first — how these values have moved):")
            for h in hist:
                key = f"{h.item_key}: " if h.item_key else ""
                lines.append(f"  {key}{h.field} = {h.value}  @ {h.observed_at}")
    runs = db.recent_runs(settings.db_path, limit=5, task_id=task.id)
    if runs:
        lines.append("RECENT RUNS: " + ", ".join(f"{r.status.value}({r.new_findings})" for r in runs))
    return "\n".join(lines)


def _build_prompt(context: str, history: list, message: str) -> str:
    parts = [_SYSTEM, context, "\n--- conversation ---"]
    for m in history:
        who = "User" if m.role == "user" else "Assistant"
        parts.append(f"{who}: {m.content}")
    parts.append(f"User: {message}")
    parts.append("Assistant:")
    return "\n".join(parts)


def send(settings: Settings, task, message: str, run_cli: RunCli = _default_run_cli) -> str:
    """Record the user's message, ask Claude, store + return the reply."""
    db.add_chat_message(settings.db_path, ChatMessage(task_id=task.id, role="user", content=message))
    history = db.list_chat_messages(settings.db_path, task.id)[:-1]  # exclude the just-added msg
    context = build_context(settings, task)
    prompt = _build_prompt(context, history, message)
    argv = [settings.claude_bin, "-p", prompt, "--output-format", "text"]
    if settings.claude_model:
        argv += ["--model", settings.claude_model]
    env = agent_env(settings, dict(os.environ))
    try:
        rc, out, err = run_cli(argv, env, settings.suggest_timeout_s)
        reply = (out or "").strip() or "(no response)"
        if rc != 0 and not (out or "").strip():
            reply = f"(the assistant failed: {(err or '').strip()[:200]})"
    except subprocess.TimeoutExpired:
        reply = "(the assistant timed out)"
    except FileNotFoundError:
        reply = f"(claude binary not found: {settings.claude_bin!r})"
    db.add_chat_message(settings.db_path, ChatMessage(task_id=task.id, role="assistant", content=reply))
    log.info("chat turn for task=%s (%d chars in, %d out)", task.name, len(message), len(reply))
    return reply

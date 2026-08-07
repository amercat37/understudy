"""Understudy — MCP control server (talk to your task list from Claude).

A minimal Model Context Protocol server over stdio, so you can point Claude Code
(or any MCP client) at Understudy and say "pause the eBay task" or "run the
Nextdoor watcher now". It exposes the control-plane verbs from `control.py`.

This is a small hand-rolled implementation of the MCP stdio JSON-RPC handshake
(``initialize`` → ``tools/list`` → ``tools/call``) — enough to be genuinely
useful and easy to read, with no extra dependency. It only manages Understudy's
own tasks; it never acts on an external service, so it's safe in read-only mode.

Run it with ``understudy mcp`` and register it in your client's MCP config.
"""
from __future__ import annotations

import json
import sys
from typing import Any

from .config import Settings
from . import control
from .logging_setup import get_logger

log = get_logger("mcp")

PROTOCOL_VERSION = "2024-11-05"


def _tools() -> list[dict]:
    return [
        {
            "name": "list_tasks",
            "description": "List all Understudy tasks with their schedule, mode, and last run.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "recent_runs",
            "description": "List recent task runs (most recent first).",
            "inputSchema": {"type": "object",
                            "properties": {"limit": {"type": "integer", "default": 20}}},
        },
        {
            "name": "pause_task",
            "description": "Pause a task by name so it stops running on its schedule.",
            "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                            "required": ["name"]},
        },
        {
            "name": "resume_task",
            "description": "Resume a paused task by name.",
            "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                            "required": ["name"]},
        },
        {
            "name": "delete_task",
            "description": "Delete a task by name (removes it from the schedule).",
            "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                            "required": ["name"]},
        },
        {
            "name": "run_task_now",
            "description": "Run a task immediately, outside its schedule, and return the result.",
            "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                            "required": ["name"]},
        },
    ]


def dispatch(settings: Settings, tool: str, args: dict) -> Any:
    """Route a tools/call to a control operation. Pure and testable."""
    if tool == "list_tasks":
        return control.list_tasks(settings)
    if tool == "recent_runs":
        return control.recent_runs(settings, int(args.get("limit", 20)))
    if tool == "pause_task":
        return control.pause(settings, args["name"])
    if tool == "resume_task":
        return control.resume(settings, args["name"])
    if tool == "delete_task":
        return control.delete(settings, args["name"])
    if tool == "run_task_now":
        return control.run_now(settings, args["name"])
    raise KeyError(f"unknown tool {tool!r}")


def handle_message(settings: Settings, msg: dict) -> dict | None:
    """Handle one JSON-RPC request; return a response dict (or None for notifications)."""
    if not isinstance(msg, dict):
        # Valid JSON but not an object — a JSON-RPC batch array or a bare scalar.
        # Dropping it keeps the stdio server alive instead of crashing the whole
        # `understudy mcp` process (and the user's MCP session) on an AttributeError.
        log.warning("dropping non-object JSON-RPC message (%s)", type(msg).__name__)
        return None
    method = msg.get("method")
    mid = msg.get("id")

    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "understudy-control", "version": "0.1.0"},
        }}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": _tools()}}
    if method == "tools/call":
        params = msg.get("params", {})
        if not isinstance(params, dict):  # JSON-RPC by-position params (an array) or a scalar
            params = {}
        name = params.get("name", "")
        args = params.get("arguments", {}) or {}
        try:
            result = dispatch(settings, name, args)
            text = json.dumps(result, indent=2)
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": text}]}}
        except Exception as exc:  # surface errors as MCP tool errors
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"error: {exc}"}],
                "isError": True}}
    # Unknown method
    if mid is not None:
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"}}
    return None


def serve_stdio(settings: Settings, stdin=None, stdout=None) -> None:
    """Line-delimited JSON-RPC over stdio. Blocks until stdin closes."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    log.info("MCP control server started (stdio)")
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            log.warning("dropping non-JSON line on stdin")
            continue
        try:
            resp = handle_message(settings, msg)
        except Exception:
            # Systemic backstop: no single malformed request may ever kill the
            # server (and the user's MCP session). Drop it, log, keep serving.
            log.exception("error handling MCP message; dropping and continuing")
            continue
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()

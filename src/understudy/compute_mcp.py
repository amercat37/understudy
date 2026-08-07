"""Understudy — the compute-sandbox MCP server (phase 2b, agent-facing).

A tiny line-delimited JSON-RPC MCP server over stdio (same shape as `mcp_server.py`) that
Claude Code spawns as a child of the agent. It exposes `run_python` / `run_shell` tools and
forwards each call to the air-gapped `compute` sidecar over the internal network. So the
model orchestrates from the app side; the code it runs executes with NO network egress in the
sidecar (see docs/DESIGN-phase2-sandbox.md).

Why a forwarder and not "just run it here": this process runs in the APP container, which HAS
internet. Running the code here would not be air-gapped. The sidecar is the jail; this is only
the bridge to it.

The working directory is the agent's per-run scratch dir (the privilege-drop cwd, e.g.
`/app/agent-work/run-XXXX`), shared with the sidecar via the `agent_workspace` volume. We pass
the sidecar a workdir RELATIVE to COMPUTE_WORKSPACE so it operates on those same files —
the agent's bound inputs are under `./in/`, and anything it writes to `./out/` is collected
as a deliverable.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

PROTOCOL_VERSION = "2024-11-05"
COMPUTE_URL = os.environ.get("COMPUTE_URL", "http://compute:8901").rstrip("/")
COMPUTE_TOKEN = os.environ.get("COMPUTE_TOKEN", "")
COMPUTE_WORKSPACE = os.environ.get("COMPUTE_WORKSPACE", "/app/agent-work")


def _workdir() -> str:
    """The sidecar workdir for this run: the agent's cwd relative to the shared workspace
    root, so both containers act on the same files. Falls back to '' (workspace root)."""
    try:
        return str(Path.cwd().resolve().relative_to(Path(COMPUTE_WORKSPACE).resolve()))
    except (ValueError, OSError):
        return ""


def _forward(path: str, payload: dict) -> dict:  # pragma: no cover - real HTTP to the sidecar
    payload = {**payload, "workdir": _workdir()}
    data = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if COMPUTE_TOKEN:
        headers["X-Compute-Token"] = COMPUTE_TOKEN
    req = urllib.request.Request(f"{COMPUTE_URL}{path}", data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=360) as resp:
        return json.loads(resp.read())


def _tools() -> list[dict]:
    return [
        {
            "name": "run_python",
            "description": ("Run Python in the air-gapped document sandbox (no internet). "
                            "Use it to read/produce/edit documents with python-docx, openpyxl, "
                            "Pillow, fpdf2, python-pptx. The working dir has your bound input "
                            "files under ./in/ ; write anything to deliver into ./out/ ."),
            "inputSchema": {"type": "object", "properties": {
                "code": {"type": "string", "description": "Python source to execute."},
                "timeout": {"type": "integer", "description": "Seconds (default 60)."},
            }, "required": ["code"]},
        },
        {
            "name": "run_shell",
            "description": ("Run a bash command in the air-gapped document sandbox (no internet). "
                            "Inputs under ./in/ ; deliver files by writing them to ./out/ ."),
            "inputSchema": {"type": "object", "properties": {
                "cmd": {"type": "string"},
                "timeout": {"type": "integer"},
            }, "required": ["cmd"]},
        },
    ]


def _call(name: str, args: dict) -> str:
    if name == "run_python":
        r = _forward("/run", {"code": args.get("code", ""), "timeout": args.get("timeout", 60)})
    elif name == "run_shell":
        r = _forward("/shell", {"cmd": args.get("cmd", ""), "timeout": args.get("timeout", 60)})
    else:
        raise ValueError(f"unknown tool: {name}")
    parts = [f"exit code: {r.get('rc')}"]
    if r.get("timed_out"):
        parts.append("(TIMED OUT)")
    if r.get("stdout"):
        parts.append("stdout:\n" + r["stdout"])
    if r.get("stderr"):
        parts.append("stderr:\n" + r["stderr"])
    return "\n".join(parts)


def handle_message(msg: dict):
    if not isinstance(msg, dict):
        return None
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
            "serverInfo": {"name": "understudy-compute", "version": "0.1.0"}}}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": _tools()}}
    if method == "tools/call":
        params = msg.get("params", {})
        if not isinstance(params, dict):
            params = {}
        try:
            text = _call(params.get("name", ""), params.get("arguments", {}) or {})
            return {"jsonrpc": "2.0", "id": mid,
                    "result": {"content": [{"type": "text", "text": text}]}}
        except (urllib.error.URLError, ValueError, OSError, json.JSONDecodeError) as exc:
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"compute sandbox error: {exc}"}],
                "isError": True}}
    if mid is not None:
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"}}
    return None


def serve_stdio(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            resp = handle_message(msg)
        except Exception:  # never let one bad message kill the bridge
            continue
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve_stdio()

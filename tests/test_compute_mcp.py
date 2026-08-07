"""Tests for the agent-facing compute MCP bridge (no real sidecar; _forward is stubbed)."""
from __future__ import annotations

import understudy.compute_mcp as cm


def test_tools_list_advertises_run_python_and_shell():
    msg = cm.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in msg["result"]["tools"]}
    assert names == {"run_python", "run_shell"}


def test_initialize_handshake():
    r = cm.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r["result"]["serverInfo"]["name"] == "understudy-compute"


def test_run_python_forwards_and_formats(monkeypatch):
    seen = {}
    def fake_forward(path, payload):
        seen["path"] = path; seen["payload"] = payload
        return {"rc": 0, "stdout": "made resume.docx", "stderr": "", "timed_out": False}
    monkeypatch.setattr(cm, "_forward", fake_forward)
    r = cm.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                           "params": {"name": "run_python", "arguments": {"code": "print(1)"}}})
    assert seen["path"] == "/run" and seen["payload"]["code"] == "print(1)"
    text = r["result"]["content"][0]["text"]
    assert "exit code: 0" in text and "made resume.docx" in text


def test_run_shell_forwards_to_shell_endpoint(monkeypatch):
    monkeypatch.setattr(cm, "_forward", lambda p, pl: {"rc": 0, "stdout": "ok", "stderr": ""})
    cm.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "run_shell", "arguments": {"cmd": "ls"}}})  # no raise


def test_sandbox_error_is_reported_not_raised(monkeypatch):
    import urllib.error
    def boom(p, pl): raise urllib.error.URLError("down")
    monkeypatch.setattr(cm, "_forward", boom)
    r = cm.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                           "params": {"name": "run_python", "arguments": {"code": "x"}}})
    assert r["result"]["isError"] is True
    assert "compute sandbox error" in r["result"]["content"][0]["text"]


def test_workdir_relative_to_workspace(monkeypatch, tmp_path):
    ws = tmp_path / "agent-work"; run = ws / "run-abc"; run.mkdir(parents=True)
    monkeypatch.setattr(cm, "COMPUTE_WORKSPACE", str(ws))
    monkeypatch.chdir(run)
    assert cm._workdir() == "run-abc"


def test_serve_stdio_dispatches_and_skips_junk():
    """Drive the stdio loop with a fake stdin: a valid request is answered, blank and
    malformed lines are skipped without killing the bridge."""
    import io
    stdin = io.StringIO('\n'  # blank → skipped
                        'not-json\n'  # bad JSON → skipped
                        '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n')
    stdout = io.StringIO()
    cm.serve_stdio(stdin=stdin, stdout=stdout)
    out = stdout.getvalue()
    # exactly one response line (the initialize), junk produced nothing
    assert out.count("\n") == 1 and "understudy-compute" in out

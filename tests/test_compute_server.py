"""Tests for the compute sandbox exec server: pure logic + the HTTP token boundary."""
from __future__ import annotations

import importlib
import json
import threading
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest


def _load(monkeypatch, tmp_path: Path, token: str = ""):
    monkeypatch.setenv("COMPUTE_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("COMPUTE_TOKEN", token)
    import understudy.compute_server as cs
    return importlib.reload(cs)


def test_resolve_workdir_stays_inside_workspace(monkeypatch, tmp_path):
    cs = _load(monkeypatch, tmp_path)
    wd = cs._resolve_workdir("job1")
    assert wd == (tmp_path / "job1").resolve() and wd.is_dir()


def test_resolve_workdir_refuses_traversal(monkeypatch, tmp_path):
    cs = _load(monkeypatch, tmp_path)
    for bad in ("../etc", "../../root", "job/../../.."):
        with pytest.raises(ValueError):
            cs._resolve_workdir(bad)


def test_run_python_executes_and_captures(monkeypatch, tmp_path):
    cs = _load(monkeypatch, tmp_path)
    r = cs._run(["python3", "-c", "print('hi')"], tmp_path, 30)
    assert r["rc"] == 0 and "hi" in r["stdout"] and r["timed_out"] is False


def test_run_enforces_timeout(monkeypatch, tmp_path):
    cs = _load(monkeypatch, tmp_path)
    r = cs._run(["python3", "-c", "import time; time.sleep(5)"], tmp_path, 1)
    assert r["timed_out"] is True and r["rc"] == 124


def test_run_timeout_is_capped(monkeypatch, tmp_path):
    monkeypatch.setenv("COMPUTE_MAX_TIMEOUT", "2")
    cs = _load(monkeypatch, tmp_path)
    # request a huge timeout; it must be clamped to MAX_TIMEOUT so a job can't hang forever
    r = cs._run(["python3", "-c", "import time; time.sleep(5)"], tmp_path, 9999)
    assert r["timed_out"] is True


# --- the HTTP boundary: token auth + routing (real in-process server, no container) ---

class _Server:
    """Boot the sandbox's real Handler on an ephemeral loopback port for the test."""
    def __init__(self, cs):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), cs.Handler)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()

    def post(self, path, body, token=None):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["X-Compute-Token"] = token
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")


def test_health_needs_no_token(monkeypatch, tmp_path):
    cs = _load(monkeypatch, tmp_path, token="s3cret")
    with _Server(cs) as srv:
        code, body = srv.get("/health")
    assert code == 200 and body == {"ok": True}


def test_post_without_token_is_rejected(monkeypatch, tmp_path):
    """SECURITY: with a token set, an unauthenticated POST must be 403 — never execute."""
    cs = _load(monkeypatch, tmp_path, token="s3cret")
    with _Server(cs) as srv:
        code, body = srv.post("/run", {"code": "open('/tmp/pwned','w')"}, token=None)
        code2, _ = srv.post("/run", {"code": "print(1)"}, token="wrong")
    assert code == 403 and "token" in body["error"]
    assert code2 == 403


def test_post_with_token_runs_code(monkeypatch, tmp_path):
    cs = _load(monkeypatch, tmp_path, token="s3cret")
    with _Server(cs) as srv:
        code, body = srv.post("/run", {"code": "print('sandbox-ok')"}, token="s3cret")
    assert code == 200 and body["rc"] == 0 and "sandbox-ok" in body["stdout"]


def test_post_traversal_workdir_is_400(monkeypatch, tmp_path):
    """SECURITY: a workdir escaping the workspace is refused before any code runs."""
    cs = _load(monkeypatch, tmp_path, token="s3cret")
    with _Server(cs) as srv:
        code, body = srv.post("/run", {"code": "print(1)", "workdir": "../../etc"}, token="s3cret")
    assert code == 400 and "escapes workspace" in body["error"]


def test_post_bad_json_is_400(monkeypatch, tmp_path):
    cs = _load(monkeypatch, tmp_path, token="s3cret")
    with _Server(cs) as srv:
        req = urllib.request.Request(f"http://127.0.0.1:{srv.port}/run", data=b"{not json",
                                     headers={"X-Compute-Token": "s3cret"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=10)
            code = 200
        except urllib.error.HTTPError as e:
            code = e.code
    assert code == 400


def test_no_token_configured_allows_calls(monkeypatch, tmp_path):
    """With COMPUTE_TOKEN unset (reachability already limited to the internal net), calls
    are allowed — the token is defense-in-depth, not the only gate."""
    cs = _load(monkeypatch, tmp_path, token="")
    with _Server(cs) as srv:
        code, body = srv.post("/run", {"code": "print('ok')"}, token=None)
    assert code == 200 and "ok" in body["stdout"]

"""Understudy — the compute sandbox exec server (phase 2b).

Runs INSIDE the `compute` sidecar container, which is attached ONLY to a Docker
`internal` network (no route to the internet — verified: a process here cannot reach
any external host) and mounts ONLY the shared workspace volume (never `data/`, so no
vault key, DB, or browser cookies are visible). It runs as a non-root user.

The agent (in the app container) reaches this over the internal network and submits code
to run — python-docx / openpyxl / Pillow etc. for producing and format-preserving-editing
documents. Because this container has no egress, that code cannot phone home: the model
orchestrates from the app side, the *code* executes air-gapped here. This is the
"power OR reach, never both" boundary (see docs/DESIGN-phase2-sandbox.md).

Transport is deliberately a tiny stdlib HTTP server — no third-party deps, so it runs even
in a minimal image, and there is nothing to keep patched. Reachability is already limited to
the internal network; a shared token (COMPUTE_TOKEN) is required as defense-in-depth so only
the app can drive it.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("COMPUTE_PORT", "8901"))
TOKEN = os.environ.get("COMPUTE_TOKEN", "")
WORKSPACE_ROOT = Path(os.environ.get("COMPUTE_WORKSPACE", "/app/agent-work")).resolve()
MAX_TIMEOUT = int(os.environ.get("COMPUTE_MAX_TIMEOUT", "300"))


def _resolve_workdir(rel: str) -> Path:
    """Resolve a caller-supplied workdir under WORKSPACE_ROOT, refusing traversal.

    Even though the container only mounts the workspace, we still confine every job to a
    path inside it so a bad `workdir` can't touch the sidecar's own files."""
    wd = (WORKSPACE_ROOT / (rel or "")).resolve()
    if wd != WORKSPACE_ROOT and WORKSPACE_ROOT not in wd.parents:
        raise ValueError(f"workdir escapes workspace: {rel!r}")
    wd.mkdir(parents=True, exist_ok=True)
    return wd


def _run(argv: list[str], workdir: Path, timeout: int) -> dict:
    timeout = max(1, min(timeout or 60, MAX_TIMEOUT))
    try:
        p = subprocess.run(argv, cwd=str(workdir), capture_output=True, text=True,
                           timeout=timeout)
        return {"rc": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "timed_out": False}
    except subprocess.TimeoutExpired as e:
        return {"rc": 124, "stdout": e.stdout or "", "stderr": f"timed out after {timeout}s",
                "timed_out": True}


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # keep the sidecar quiet; the app logs the run
        pass

    def do_GET(self):
        if self.path == "/health":
            return self._reply(200, {"ok": True})
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        if TOKEN and self.headers.get("X-Compute-Token", "") != TOKEN:
            return self._reply(403, {"error": "bad or missing token"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._reply(400, {"error": "bad JSON body"})
        try:
            workdir = _resolve_workdir(req.get("workdir", ""))
        except ValueError as e:
            return self._reply(400, {"error": str(e)})
        timeout = int(req.get("timeout", 60))

        if self.path == "/run":  # run python code
            code = req.get("code", "")
            fd, tmp = tempfile.mkstemp(suffix=".py", dir=str(workdir))
            try:
                Path(tmp).write_text(code)
                os.close(fd)
                return self._reply(200, _run(["python3", tmp], workdir, timeout))
            finally:
                Path(tmp).unlink(missing_ok=True)
        if self.path == "/shell":  # run a shell command
            return self._reply(200, _run(["bash", "-lc", req.get("cmd", "")], workdir, timeout))
        self._reply(404, {"error": "not found"})


def main() -> None:
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[compute] exec server on :{PORT} workspace={WORKSPACE_ROOT} "
          f"token={'set' if TOKEN else 'UNSET'}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()

"""Cookie sealing (phase 2a): run the Playwright browser as a SEPARATE uid.

When `settings.isolate_browser` is on, a run does NOT let the agent spawn Playwright as its
own stdio child (which would share the agent's uid and let it Read the cookie files).
Instead the app (root) starts a Playwright MCP **SSE server as the browser uid** for the
duration of the run; the agent connects to it over localhost and drives the browser, but the
profile is owned 0700 by the browser uid so the agent (a different uid) can't read the
cookies. Per-run lifecycle mirrors today's stdio browser (it exists only during a run), so
the interactive noVNC login still gets the profile to itself between runs.

Off (browser_uid=0) this module is never touched — the historical stdio path is unchanged.
"""
from __future__ import annotations

import glob
import os
import signal
import socket
import subprocess
import time
from typing import Optional

from .config import Settings
from .logging_setup import get_logger

log = get_logger("browser_server")

# Pinned (not @latest): npx resolves "@latest" against npm on EVERY launch, so the browser
# tool could silently upgrade between runs. Keep in step with PLAYWRIGHT_MCP_VERSION in the
# Dockerfile and the pin in .mcp.json — tests/test_version_pins.py enforces it.
PLAYWRIGHT_MCP_PACKAGE = "@playwright/mcp@0.0.87"


def _chromium_path() -> Optional[str]:
    hits = sorted(glob.glob("/ms-playwright/chromium-*/chrome-linux/chrome"))
    return hits[0] if hits else None


def _wait_listening(port: int, timeout: float = 30.0) -> bool:
    """Block until something accepts TCP on 127.0.0.1:port (the SSE server is up)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.25)
    return False


def mcp_url(settings: Settings) -> str:
    return f"http://127.0.0.1:{settings.browser_mcp_port}/mcp"


class BrowserServer:
    """A per-run Playwright SSE server running as the browser uid. Use as a context manager."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.proc: Optional[subprocess.Popen] = None

    def __enter__(self) -> "BrowserServer":
        s = self.settings
        chrome = _chromium_path()
        argv = ["npx", "-y", PLAYWRIGHT_MCP_PACKAGE,
                "--port", str(s.browser_mcp_port), "--host", "127.0.0.1", "--headless",
                "--user-data-dir", str(s.profile_dir), "--viewport-size", "1280,900",
                "--allowed-hosts", "*"]
        if chrome:
            argv += ["--executable-path", chrome]
        home = str(s.browser_home)
        env = dict(os.environ)
        env.update({"HOME": home, "USER": "browser", "LOGNAME": "browser",
                    "XDG_CACHE_HOME": f"{home}/.cache", "XDG_CONFIG_HOME": f"{home}/.config",
                    "npm_config_cache": f"{home}/.npm"})
        gid = s.effective_browser_gid
        kwargs: dict = {"start_new_session": True, "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL, "cwd": home}
        if os.geteuid() == 0:  # only root can drop to the browser uid
            kwargs.update({"user": s.browser_uid, "group": gid, "extra_groups": []})
        self.proc = subprocess.Popen(argv, env=env, **kwargs)
        if not _wait_listening(s.browser_mcp_port):
            self.__exit__(None, None, None)
            raise RuntimeError(f"browser SSE server did not come up on :{s.browser_mcp_port}")
        log.info("browser server up (uid=%d) at %s", s.browser_uid, mcp_url(s))
        return self

    def __exit__(self, *exc) -> None:
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            self.proc.wait(timeout=10)
        except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        finally:
            self.proc = None

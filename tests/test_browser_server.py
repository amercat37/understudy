"""Cookie-sealing wiring (no real browser started): config, mcp rewrite, run ctx."""
from __future__ import annotations

import dataclasses
import json
import contextlib

from understudy import browser_server, mcp_runtime, runner
from understudy.config import Settings


def test_isolate_browser_flag_off_by_default(settings):
    assert settings.isolate_browser is False
    s = dataclasses.replace(settings, browser_uid=1001)
    assert s.isolate_browser is True and s.effective_browser_gid == 1001


def test_mcp_url_uses_configured_port(settings):
    s = dataclasses.replace(settings, browser_mcp_port=8931)
    assert browser_server.mcp_url(s) == "http://127.0.0.1:8931/mcp"


def test_browser_ctx_is_nullcontext_when_off(settings):
    ctx = runner._browser_ctx(settings)
    assert isinstance(ctx, contextlib.nullcontext)


def test_browser_ctx_is_browser_server_when_on(settings):
    s = dataclasses.replace(settings, browser_uid=1001)
    ctx = runner._browser_ctx(s)
    assert isinstance(ctx, browser_server.BrowserServer)  # constructed, not started


def test_prepare_rewrites_playwright_to_sse_when_isolated(settings, synced_task, tmp_path):
    base = tmp_path / ".mcp.json"
    base.write_text(json.dumps({"mcpServers": {"playwright": {"command": "npx",
                    "args": ["-y", "@playwright/mcp@latest"]}}}))
    s = dataclasses.replace(settings, mcp_config=base, browser_uid=1001, browser_mcp_port=8931)
    path, grants, is_temp = mcp_runtime.prepare(s, synced_task)
    assert is_temp is True
    pw = json.loads(path.read_text())["mcpServers"]["playwright"]
    assert pw == {"type": "http", "url": "http://127.0.0.1:8931/mcp"}
    path.unlink()


def test_prepare_keeps_stdio_playwright_when_not_isolated(settings, synced_task, tmp_path):
    base = tmp_path / ".mcp.json"
    base.write_text(json.dumps({"mcpServers": {"playwright": {"command": "npx", "args": ["x"]}}}))
    s = dataclasses.replace(settings, mcp_config=base)  # browser_uid=0
    path, grants, is_temp = mcp_runtime.prepare(s, synced_task)
    # no bound servers/compute/isolation → returns the base stdio config untouched
    assert path == base and is_temp is False
    assert "command" in json.loads(base.read_text())["mcpServers"]["playwright"]


# --- SECURITY: the privilege drop must never silently regress ---------------------
# The whole point of cookie sealing is that the browser runs as a DIFFERENT uid than the
# agent. That is enforced by exactly one thing — the user=/group= kwargs to Popen — and it
# only ever runs live in-container as root, so without these tests a refactor could drop
# the kwargs and CI would stay green while the agent silently regained cookie access.

class _FakeProc:
    pid = 4242

    def wait(self, timeout=None):
        return 0


def _stub_launch(monkeypatch, *, euid: int, chromium=None):
    """Stub everything __enter__ touches except the Popen kwargs we're asserting on."""
    captured = {}

    def fake_popen(argv, env=None, **kwargs):
        captured["argv"] = argv
        captured["env"] = env
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr(browser_server.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(browser_server, "_wait_listening", lambda port, timeout=30.0: True)
    monkeypatch.setattr(browser_server.os, "geteuid", lambda: euid)
    monkeypatch.setattr(browser_server, "_chromium_path", lambda: chromium)
    # __exit__ cleanup must not touch a real process group
    monkeypatch.setattr(browser_server.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(browser_server.os, "killpg", lambda pgid, sig: None)
    return captured


def test_browser_server_drops_to_browser_uid_when_root(monkeypatch, settings):
    """As root, Popen MUST carry user=browser_uid, group=browser_gid, extra_groups=[] —
    this is the wall that stops the agent (a different uid) from reading the cookies."""
    s = dataclasses.replace(settings, browser_uid=1001, browser_mcp_port=8931)
    captured = _stub_launch(monkeypatch, euid=0)
    with browser_server.BrowserServer(s):
        pass
    kw = captured["kwargs"]
    assert kw["user"] == 1001
    assert kw["group"] == s.effective_browser_gid == 1001
    assert kw["extra_groups"] == []
    assert kw["start_new_session"] is True   # own process group → clean kill on exit


def test_browser_server_no_privilege_kwargs_when_not_root(monkeypatch, settings):
    """Non-root (tests / dev) can't setuid, so the kwargs are omitted rather than crashing —
    the drop is a root-only hardening, never a hard requirement to start."""
    s = dataclasses.replace(settings, browser_uid=1001, browser_mcp_port=8931)
    captured = _stub_launch(monkeypatch, euid=1000)
    with browser_server.BrowserServer(s):
        pass
    kw = captured["kwargs"]
    assert "user" not in kw and "group" not in kw and "extra_groups" not in kw


def test_browser_server_argv_is_headless_bound_to_profile(monkeypatch, settings):
    """The launched server must be headless, loopback-only, and pinned to the sealed
    profile dir (never a fresh anonymous one) so the saved logins are the ones used."""
    s = dataclasses.replace(settings, browser_uid=1001, browser_mcp_port=8931)
    captured = _stub_launch(monkeypatch, euid=0, chromium="/ms-playwright/chromium-1/chrome-linux/chrome")
    with browser_server.BrowserServer(s):
        pass
    argv = captured["argv"]
    assert "--headless" in argv
    assert "127.0.0.1" in argv and str(s.browser_mcp_port) in argv
    i = argv.index("--user-data-dir")
    assert argv[i + 1] == str(s.profile_dir)
    j = argv.index("--executable-path")
    assert argv[j + 1] == "/ms-playwright/chromium-1/chrome-linux/chrome"
    # the browser subprocess runs with the browser HOME, not the agent's/root's
    assert captured["env"]["HOME"] == str(s.browser_home)


def test_browser_server_raises_if_it_never_listens(monkeypatch, settings):
    """If the SSE server never comes up, __enter__ must tear down and raise — a run must
    not proceed believing it has a browser when it doesn't."""
    import pytest
    s = dataclasses.replace(settings, browser_uid=1001, browser_mcp_port=8931)
    _stub_launch(monkeypatch, euid=0)
    monkeypatch.setattr(browser_server, "_wait_listening", lambda port, timeout=30.0: False)
    with pytest.raises(RuntimeError):
        with browser_server.BrowserServer(s):
            pass

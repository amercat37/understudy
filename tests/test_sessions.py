"""Tests for the interactive-login launcher — spawn injected, no real browser."""
from __future__ import annotations

import dataclasses

import pytest

from understudy.sessions import LoginLauncher


class FakeProc:
    """Minimal stand-in for subprocess.Popen."""
    def __init__(self, pid=424242):
        self.pid = pid
        self._alive = True
        self.terminated = False

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self.terminated = True
        self._alive = False

    def wait(self, timeout=None):
        self._alive = False
        return 0


@pytest.fixture
def launcher(settings, tmp_path):
    # point scripts_dir at a temp dir with a dummy login.sh so start() passes its check
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "login.sh").write_text("#!/usr/bin/env bash\necho hi\n")
    s = dataclasses.replace(settings, scripts_dir=scripts)
    procs = []

    def spawn(argv, env):
        p = FakeProc()
        procs.append((argv, env, p))
        return p

    lch = LoginLauncher(s, spawn=spawn)
    lch._spawned = procs  # expose for assertions
    return lch


def test_starts_and_reports_running(launcher):
    res = launcher.start("https://www.ebay.com")
    assert res["ok"] and res["running"]
    assert res["url"] == "https://www.ebay.com"
    assert launcher.is_running()
    # the login.sh path and url were passed to the spawn
    argv, env, _ = launcher._spawned[0]
    assert argv[0] == "bash" and argv[-1] == "https://www.ebay.com"
    assert env["UNDERSTUDY_PROFILE_DIR"] == str(launcher.settings.profile_dir)


def test_second_start_is_rejected(launcher):
    launcher.start("https://a.com")
    res = launcher.start("https://b.com")
    assert not res["ok"]
    assert "already running" in res["error"]
    assert len(launcher._spawned) == 1  # did not spawn a second process


def test_stop_clears_running(launcher):
    launcher.start("https://a.com")
    res = launcher.stop()
    assert res["ok"] and res["running"] is False
    assert not launcher.is_running()
    assert launcher.status()["running"] is False


def test_status_when_process_exits_on_its_own(launcher):
    launcher.start("https://a.com")
    # simulate the login process finishing (user closed it)
    launcher._proc._alive = False
    st = launcher.status()
    assert st["running"] is False
    assert st["url"] == ""


def test_start_without_login_script(settings, tmp_path):
    empty = tmp_path / "no_scripts"
    empty.mkdir()
    s = dataclasses.replace(settings, scripts_dir=empty)
    lch = LoginLauncher(s, spawn=lambda argv, env: FakeProc())
    res = lch.start("https://a.com")
    assert not res["ok"]
    assert "not found" in res["error"]


def test_default_novnc_port(launcher):
    assert launcher.status()["novnc_port"] == 6080


# --- unified "Logins" panel: cookie presence + run-derived health -------------
import sqlite3

from understudy.models import SessionHealth, SessionState
from understudy.sessions import (
    LoginRow, _registrable_domain, login_domains, merge_logins,
)


def _seed_cookie_db(profile_dir, host_keys, httponly=True):
    """Write a minimal Chromium-shaped Cookies DB with the given host_keys.

    ``host_keys`` may be plain strings (HttpOnly by default) or ``(host, httponly)``
    tuples to model JS-readable tracker cookies."""
    default = profile_dir / "Default"
    default.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(default / "Cookies")
    con.execute("CREATE TABLE cookies "
                "(host_key TEXT, name TEXT, value TEXT, is_httponly INTEGER)")
    rows = []
    for h in host_keys:
        host, ho = h if isinstance(h, tuple) else (h, httponly)
        rows.append((host, "sid", "encrypted", 1 if ho else 0))
    con.executemany(
        "INSERT INTO cookies(host_key, name, value, is_httponly) VALUES(?,?,?,?)",
        rows)
    con.commit()
    con.close()


@pytest.mark.parametrize("host_key,expected", [
    (".ebay.com", "ebay.com"),
    ("www.ebay.com", "ebay.com"),
    (".www.ebay.com", "ebay.com"),
    ("ebay.com", "ebay.com"),
    ("localhost", "localhost"),
    (".example.co.uk", "example.co.uk"),
    ("shop.example.co.uk", "example.co.uk"),
    ("", ""),
])
def test_registrable_domain(host_key, expected):
    assert _registrable_domain(host_key) == expected


def test_login_domains_reads_distinct_hosts(settings, tmp_path):
    prof = tmp_path / "prof"
    _seed_cookie_db(prof, [".ebay.com", "www.ebay.com", ".google.com"])
    assert login_domains(prof) == {"ebay.com", "google.com"}


def test_login_domains_filters_out_tracker_cookies(tmp_path):
    """A JS-readable third-party tracker cookie (not HttpOnly) is not a login."""
    prof = tmp_path / "prof"
    _seed_cookie_db(prof, [(".ebay.com", True), (".criteo.com", False)])
    assert login_domains(prof) == {"ebay.com"}


def test_login_domains_missing_profile_is_empty(tmp_path):
    assert login_domains(tmp_path / "nope") == set()


def test_login_domains_tolerates_foreign_db(tmp_path):
    """A file that isn't a cookie DB must degrade to empty, not raise."""
    default = tmp_path / "prof" / "Default"
    default.mkdir(parents=True)
    con = sqlite3.connect(default / "Cookies")
    con.execute("CREATE TABLE notcookies (x TEXT)")  # no host_key column
    con.commit()
    con.close()
    assert login_domains(tmp_path / "prof") == set()


def test_merge_seeded_only():
    """Cookies on disk with no run yet -> 'seeded, not verified'."""
    rows = merge_logins({"ebay.com"}, [])
    assert rows == [LoginRow(domain="ebay.com", status="seeded")]


def test_merge_health_overlays_cookie_domain():
    """A healthy run against 'ebay' overlays onto the ebay.com cookie row."""
    health = [SessionHealth(site="ebay", state=SessionState.HEALTHY,
                            note="run ok", last_checked="2026-08-01T00:00:00Z")]
    rows = merge_logins({"ebay.com", "google.com"}, health)
    by_dom = {r.domain: r for r in rows}
    assert by_dom["ebay.com"].status == "healthy"
    assert by_dom["ebay.com"].note == "run ok"
    assert by_dom["google.com"].status == "seeded"


def test_merge_logged_out_overrides_stale_cookies():
    health = [SessionHealth(site="https://www.ebay.com/sh/lst",
                            state=SessionState.LOGGED_OUT, note="needs_login")]
    rows = merge_logins({"ebay.com"}, health)
    assert rows[0].status == "logged_out"  # cookies present but last run hit a wall


def test_merge_health_without_cookies_still_shows():
    """A logged-out signal survives even if the profile has no cookies for it."""
    health = [SessionHealth(site="ebay", state=SessionState.LOGGED_OUT)]
    rows = merge_logins(set(), health)
    assert len(rows) == 1 and rows[0].status == "logged_out"


def test_merge_unknown_state_is_seeded():
    health = [SessionHealth(site="ebay", state=SessionState.UNKNOWN)]
    rows = merge_logins({"ebay.com"}, health)
    assert rows[0].status == "seeded"


# --- blocklist + hide + forget (Logins panel curation) -----------------------
def test_merge_hides_tracker_seeded_but_not_agent_reported():
    rows = {r.domain: r for r in merge_logins(
        {"doubleclick.net", "ebay.com", "criteo.com"},
        [SessionHealth(site="criteo.com", state=SessionState.HEALTHY)])}
    assert rows["doubleclick.net"].hidden is True and rows["doubleclick.net"].user_hidden is False
    assert rows["ebay.com"].hidden is False                 # real login, seeded -> visible
    assert rows["criteo.com"].hidden is False               # agent reported it -> shows despite blocklist


def test_merge_user_hidden_flag():
    rows = {r.domain: r for r in merge_logins({"ebay.com"}, [], hidden_domains={"ebay.com"})}
    assert rows["ebay.com"].hidden is True and rows["ebay.com"].user_hidden is True


def test_delete_cookies_removes_domain_and_subdomains(tmp_path):
    from understudy.sessions import delete_cookies
    prof = tmp_path / "prof"
    _seed_cookie_db(prof, [".ebay.com", "www.ebay.com", "accounts.ebay.com", ".google.com"])
    assert delete_cookies(prof, "ebay.com") == 3
    assert login_domains(prof) == {"google.com"}


def test_delete_cookies_missing_profile_is_zero(tmp_path):
    from understudy.sessions import delete_cookies
    assert delete_cookies(tmp_path / "nope", "ebay.com") == 0

"""Tests for web hardening: login lockout, POST cap, CSRF, healthz, cookies, proxy."""
from __future__ import annotations

import dataclasses
import re

import pytest

from understudy import appconfig, websecurity
from understudy.web import create_app


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


# --- LoginGuard ---------------------------------------------------------
def _guard(settings, **over):
    s = dataclasses.replace(settings, login_max_attempts=3, login_window_s=100,
                            login_lockout_s=200, **over)
    clock = FakeClock()
    return websecurity.LoginGuard(s, clock=clock), clock


def test_login_guard_locks_after_max_failures(settings):
    g, clock = _guard(settings)
    assert g.retry_after("1.1.1.1") == 0
    for _ in range(3):
        g.record_failure("1.1.1.1")
    assert g.retry_after("1.1.1.1") > 0          # now locked


def test_login_guard_success_clears(settings):
    g, clock = _guard(settings)
    g.record_failure("1.1.1.1")
    g.record_failure("1.1.1.1")
    g.record_success("1.1.1.1")
    for _ in range(2):                            # counter reset -> two more is fine
        g.record_failure("1.1.1.1")
    assert g.retry_after("1.1.1.1") == 0


def test_login_guard_lockout_expires(settings):
    g, clock = _guard(settings)
    for _ in range(3):
        g.record_failure("1.1.1.1")
    assert g.retry_after("1.1.1.1") > 0
    clock.advance(201)                            # past lockout_s=200
    assert g.retry_after("1.1.1.1") == 0


def test_login_guard_is_per_ip(settings):
    g, _ = _guard(settings)
    for _ in range(3):
        g.record_failure("1.1.1.1")
    assert g.retry_after("1.1.1.1") > 0
    assert g.retry_after("2.2.2.2") == 0          # a different IP is unaffected


# --- PostLimiter --------------------------------------------------------
def test_post_limiter_caps_and_slides(settings):
    s = dataclasses.replace(settings, post_max_per_window=2, post_window_s=10)
    clock = FakeClock()
    pl = websecurity.PostLimiter(s, clock=clock)
    assert pl.allow("ip") is True
    assert pl.allow("ip") is True
    assert pl.allow("ip") is False               # 3rd within window blocked
    clock.advance(11)
    assert pl.allow("ip") is True                # window slid


def test_post_limiter_disabled_when_zero(settings):
    s = dataclasses.replace(settings, post_max_per_window=0)
    pl = websecurity.PostLimiter(s)
    for _ in range(1000):
        assert pl.allow("ip") is True


# --- integration app (CSRF + rate limiting ON) --------------------------
@pytest.fixture
def secure_app(settings):
    s = dataclasses.replace(settings, csrf_enabled=True, rate_limit_enabled=True)
    appconfig.set_password(s.db_path, "supersecret")
    app = create_app(s)
    app.config["TESTING"] = True
    return app


def _csrf_from(html: bytes) -> str:
    m = re.search(rb'name="csrf_token" value="([^"]+)"', html)
    return m.group(1).decode() if m else ""


def test_healthz_open_and_ok(secure_app):
    c = secure_app.test_client()
    r = c.get("/healthz")
    assert r.status_code == 200 and r.data == b"ok"


def test_post_without_csrf_is_rejected(secure_app):
    c = secure_app.test_client()
    r = c.post("/login", data={"password": "supersecret"})
    assert r.status_code == 400                   # blocked before password check


def test_post_with_csrf_is_accepted(secure_app):
    c = secure_app.test_client()
    token = _csrf_from(c.get("/login").data)
    assert token
    r = c.post("/login", data={"password": "supersecret", "csrf_token": token},
               follow_redirects=False)
    assert r.status_code == 302                   # logged in


def test_login_lockout_via_http(secure_app):
    s = secure_app.config["SETTINGS"]
    c = secure_app.test_client()
    token = _csrf_from(c.get("/login").data)
    # exhaust attempts with the wrong password
    for _ in range(s.login_max_attempts):
        c.post("/login", data={"password": "wrong", "csrf_token": token})
    # even the correct password is now refused with 429
    r = c.post("/login", data={"password": "supersecret", "csrf_token": token})
    assert r.status_code == 429


# --- cookies & proxy ----------------------------------------------------
def test_secure_cookie_follows_behind_proxy(settings):
    s = dataclasses.replace(settings, behind_proxy=True)
    app = create_app(s)
    assert app.config["SESSION_COOKIE_SECURE"] is True
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_secure_cookie_off_without_proxy(settings):
    app = create_app(settings)  # behind_proxy False
    assert app.config["SESSION_COOKIE_SECURE"] is False


def test_secure_cookie_explicit_override(settings):
    s = dataclasses.replace(settings, behind_proxy=False, session_cookie_secure=True)
    app = create_app(s)
    assert app.config["SESSION_COOKIE_SECURE"] is True


def test_proxyfix_applied_only_when_behind_proxy(settings):
    from werkzeug.middleware.proxy_fix import ProxyFix
    plain = create_app(settings)
    assert not isinstance(plain.wsgi_app, ProxyFix)
    proxied = create_app(dataclasses.replace(settings, behind_proxy=True, proxy_hops=2))
    assert isinstance(proxied.wsgi_app, ProxyFix)

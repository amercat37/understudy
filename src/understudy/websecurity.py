"""Understudy — web hardening for internet-facing (behind-a-proxy) deployment.

Under the original "localhost + SSH tunnel" posture the dashboard password was a
second lock behind the tunnel. Behind an HTTPS reverse proxy (Traefik, optionally
Cloudflare) the password becomes the *only* application lock, so this module adds
the pieces that model assumes:

* **ProxyFix** — trust ``X-Forwarded-Proto/Host/For`` from exactly ``proxy_hops``
  proxies, so Flask knows it's on HTTPS and sees the real client IP. Trusting the
  right number of hops is a security requirement: too many lets a client spoof
  its IP and slip rate limits. Safe only because the app port isn't publicly
  reachable — only the proxy can talk to it.
* **LoginGuard** — in-memory brute-force lockout on the login route.
* **PostLimiter** — an optional global per-IP cap on POSTs.
* **CSRF** — a per-session token required on every state-changing request.

The limiters take an injectable clock so they're tested without sleeping.
"""
from __future__ import annotations

import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Callable

from flask import request, session

from .config import Settings
from .logging_setup import get_logger

log = get_logger("websecurity")

Clock = Callable[[], float]


# --- reverse proxy ------------------------------------------------------
def apply_proxy_fix(app, settings: Settings) -> None:
    """Wrap the WSGI app so X-Forwarded-* headers are trusted for `proxy_hops`."""
    if not settings.behind_proxy:
        return
    from werkzeug.middleware.proxy_fix import ProxyFix
    hops = max(1, settings.proxy_hops)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)
    log.info("ProxyFix enabled: trusting %d proxy hop(s) for X-Forwarded-*", hops)


def client_ip() -> str:
    """The client IP. After ProxyFix, ``remote_addr`` is already the real client."""
    return request.remote_addr or "unknown"


# --- login brute-force lockout -----------------------------------------
class LoginGuard:
    """Lock out an IP after too many failed logins within a window.

    Not a general limiter — it exists to blunt password guessing now that the
    dashboard password is the only application lock."""

    def __init__(self, settings: Settings, clock: Clock = time.monotonic):
        self.max_attempts = settings.login_max_attempts
        self.window_s = settings.login_window_s
        self.lockout_s = settings.login_lockout_s
        self._clock = clock
        self._fails: dict[str, deque] = defaultdict(deque)
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def retry_after(self, ip: str) -> int:
        """Seconds the IP must wait, or 0 if it may try now."""
        with self._lock:
            until = self._locked_until.get(ip, 0.0)
            remaining = until - self._clock()
            return int(remaining) + 1 if remaining > 0 else 0

    def record_failure(self, ip: str) -> None:
        with self._lock:
            now = self._clock()
            fails = self._fails[ip]
            fails.append(now)
            while fails and now - fails[0] > self.window_s:
                fails.popleft()
            if len(fails) >= self.max_attempts:
                self._locked_until[ip] = now + self.lockout_s
                fails.clear()
                log.warning("login lockout: ip=%s locked for %ds after %d failures",
                            ip, self.lockout_s, self.max_attempts)

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)
            self._locked_until.pop(ip, None)


# --- global per-IP POST cap --------------------------------------------
class PostLimiter:
    """A coarse per-IP cap on POSTs, to blunt scripted abuse. 0 = disabled."""

    def __init__(self, settings: Settings, clock: Clock = time.monotonic):
        self.max_per_window = settings.post_max_per_window
        self.window_s = settings.post_window_s
        self._clock = clock
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, ip: str) -> bool:
        if self.max_per_window <= 0:
            return True
        with self._lock:
            now = self._clock()
            hits = self._hits[ip]
            while hits and now - hits[0] > self.window_s:
                hits.popleft()
            if len(hits) >= self.max_per_window:
                return False
            hits.append(now)
            return True


# --- CSRF ---------------------------------------------------------------
_CSRF_SESSION_KEY = "csrf_token"
_CSRF_FORM_FIELD = "csrf_token"
_CSRF_HEADER = "X-CSRF-Token"


def get_csrf_token() -> str:
    """The current session's CSRF token, creating one on first use."""
    token = session.get(_CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[_CSRF_SESSION_KEY] = token
    return token


def submitted_csrf_token() -> str:
    """Read the token the client sent, from the form field or the header."""
    if request.form and request.form.get(_CSRF_FORM_FIELD):
        return request.form.get(_CSRF_FORM_FIELD, "")
    return request.headers.get(_CSRF_HEADER, "")


def csrf_ok() -> bool:
    expected = session.get(_CSRF_SESSION_KEY, "")
    submitted = submitted_csrf_token()
    return bool(expected) and secrets.compare_digest(expected, submitted)

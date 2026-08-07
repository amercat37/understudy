"""Understudy — dashboard authentication.

The dashboard can change safety modes and write credentials, so even though it's
localhost-only it sits behind a password. The flow is deliberately minimal:

* **First run** — no password is set yet, so every page redirects to ``/setup``
  where you choose one. It's hashed (werkzeug) and stored in the ``config`` table.
* **After that** — ``/login`` checks the hash; a signed Flask session cookie keeps
  you in. ``@login_required`` guards every real route.

The Flask session-signing secret is generated once and persisted in ``config`` so
sessions survive restarts without you setting an env var.
"""
from __future__ import annotations

import secrets as _secrets
from functools import wraps

from flask import redirect, session, url_for

from . import appconfig
from .config import Settings
from .logging_setup import get_logger

log = get_logger("webauth")

_SESSION_KEY = "web_session_secret"


def session_secret(settings: Settings) -> str:
    """Stable Flask signing secret; generated once and persisted in the DB."""
    existing = appconfig.get(settings.db_path, _SESSION_KEY)
    if existing:
        return existing
    generated = _secrets.token_hex(32)
    appconfig.set(settings.db_path, _SESSION_KEY, generated)
    log.info("generated a dashboard session secret (persisted in config)")
    return generated


def is_authenticated() -> bool:
    return bool(session.get("auth"))


def login_required(fn):
    """Guard a route: force first-run setup, then require a login."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        from flask import current_app
        settings: Settings = current_app.config["SETTINGS"]
        if not appconfig.password_is_set(settings.db_path):
            return redirect(url_for("setup"))
        if not is_authenticated():
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper

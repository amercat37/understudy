"""Understudy — credential 'Test' helpers for the dashboard.

Each `test_*` returns ``(ok: bool, message: str)`` and NEVER raises — a failure is
reported, not thrown. The network / subprocess is injected so the unit tests never
touch the wire. These are read-only checks: they verify a credential works, they
never send a message, post, or change anything.
"""
from __future__ import annotations

import json
import os
import smtplib
import urllib.request

from . import resolve
from .config import Settings
from .logging_setup import get_logger

log = get_logger("credtest")


# --------------------------------------------------------------- email (SMTP)
def _default_smtp_login(host: str, port: int, user: str, password: str) -> None:
    with smtplib.SMTP(host, port, timeout=15) as s:
        s.starttls()
        s.login(user, password)


def test_email(settings: Settings, login_fn=None) -> "tuple[bool, str]":
    c = resolve.email_config(settings)
    if not (c["host"] and c["user"] and c["password"]):
        return False, "Not fully configured — need SMTP host, user, and an app password."
    login = login_fn or _default_smtp_login
    try:
        login(c["host"], c["port"], c["user"], c["password"])
    except Exception as exc:  # noqa: BLE001 - report any failure, never raise
        return False, f"SMTP login to {c['host']}:{c['port']} failed: {str(exc)[:200]}"
    return True, f"Connected to {c['host']} and signed in as {c['user']}."


# --------------------------------------------------------------- Slack bot token
def _default_slack_auth_test(token: str) -> "tuple[int, dict]":
    req = urllib.request.Request(
        "https://slack.com/api/auth.test", data=b"",
        headers={"Authorization": f"Bearer {token}"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:  # nosec - fixed Slack URL
        return r.status, json.loads(r.read().decode("utf-8"))


def test_slack_bot(settings: Settings, auth_fn=None) -> "tuple[bool, str]":
    token = resolve.slack_bot_token(settings)
    if not token:
        return False, "No Slack bot token set."
    auth = auth_fn or _default_slack_auth_test
    try:
        status, data = auth(token)
    except Exception as exc:  # noqa: BLE001
        return False, f"Slack auth.test failed: {str(exc)[:200]}"
    if status == 200 and data.get("ok"):
        return True, f"Authenticated as {data.get('user', '?')} in workspace {data.get('team', '?')}."
    return False, f"Slack rejected the token: {data.get('error', 'unknown error')}"


# --------------------------------------------------------------- Slack app token
def test_slack_app(settings: Settings) -> "tuple[bool, str]":
    token = resolve.slack_app_token(settings)
    if not token:
        return False, "No Slack app-level token set (optional — only needed for interactive buttons)."
    if not token.startswith("xapp-"):
        return False, "That doesn't look like an app-level token (it should start with 'xapp-')."
    return True, ("Format looks right (xapp-…). Socket Mode has no offline ping — the real check "
                  "happens when the interactive listener connects.")


# --------------------------------------------------------------- Claude token
def test_claude(settings: Settings, run_cli=None) -> "tuple[bool, str]":
    if not resolve.claude_token(settings):
        return False, "No Claude token set."
    from .agent import _default_run_cli, agent_env
    run = run_cli or _default_run_cli
    env = agent_env(settings, dict(os.environ))
    argv = [settings.claude_bin, "-p", "Reply with the single word: OK", "--output-format", "text"]
    if settings.claude_model:
        argv += ["--model", settings.claude_model]
    try:
        rc, out, err = run(argv, env, 60)
    except FileNotFoundError:
        return False, f"claude binary not found: {settings.claude_bin!r}."
    except Exception as exc:  # noqa: BLE001 (incl. subprocess timeout)
        return False, f"Claude test failed: {str(exc)[:200]}"
    if rc == 0 and (out or "").strip():
        return True, f"Claude responded on your subscription ({out.strip()[:60]})."
    return False, f"Claude call failed (exit {rc}): {((err or out) or '').strip()[:200]}"


def run_test(settings: Settings, kind: str) -> "tuple[bool, str]":
    """Dispatch a test by name for the dashboard route."""
    fns = {"email": test_email, "slack_bot": test_slack_bot,
           "slack_app": test_slack_app, "claude": test_claude}
    fn = fns.get(kind)
    if not fn:
        return False, f"Unknown credential {kind!r}."
    ok, msg = fn(settings)
    log.info("credential test kind=%s ok=%s", kind, ok)
    return ok, msg

"""Credential 'Test' button helpers — all network/subprocess injected, no wire."""
from __future__ import annotations

from understudy import appconfig, credtest
from understudy.vault import Vault


def test_email_unconfigured_reports_missing(settings):
    ok, msg = credtest.test_email(settings)
    assert ok is False and "configured" in msg.lower()


def test_email_login_success_and_failure(settings):
    appconfig.set(settings.db_path, "email_smtp_host", "smtp.gmail.com")
    appconfig.set(settings.db_path, "email_smtp_user", "user@example.com")
    Vault(settings).set("email_password", "system", {"value": "pw"})
    ok, msg = credtest.test_email(settings, login_fn=lambda h, p, u, pw: None)
    assert ok and "smtp.gmail.com" in msg

    def boom(h, p, u, pw):
        raise OSError("535 auth failed")
    ok, msg = credtest.test_email(settings, login_fn=boom)
    assert ok is False and "535" in msg


def test_slack_bot_auth(settings):
    assert credtest.test_slack_bot(settings)[0] is False   # no token
    Vault(settings).set("slack_bot_token", "system", {"value": "xoxb-abc"})
    ok, msg = credtest.test_slack_bot(settings, auth_fn=lambda t: (200, {"ok": True, "user": "understudy", "team": "Acme"}))
    assert ok and "understudy" in msg
    ok, msg = credtest.test_slack_bot(settings, auth_fn=lambda t: (200, {"ok": False, "error": "invalid_auth"}))
    assert ok is False and "invalid_auth" in msg


def test_slack_app_format(settings):
    assert credtest.test_slack_app(settings)[0] is False    # not set
    Vault(settings).set("slack_app_token", "system", {"value": "xapp-123"})
    assert credtest.test_slack_app(settings)[0] is True
    Vault(settings).set("slack_app_token", "system", {"value": "nope"})
    assert credtest.test_slack_app(settings)[0] is False


def test_claude_token(settings):
    # (the test settings fixture already carries a token; always inject run_cli so no
    # real `claude` subprocess is spawned)
    Vault(settings).set("claude_token", "system", {"value": "tok"})
    assert credtest.test_claude(settings, run_cli=lambda a, e, t: (0, "OK", ""))[0] is True
    ok, msg = credtest.test_claude(settings, run_cli=lambda a, e, t: (1, "", "auth error"))
    assert ok is False and "auth error" in msg

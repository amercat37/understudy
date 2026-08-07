"""Tests for effective-value resolution (vault/DB over env defaults)."""
from __future__ import annotations

from understudy import appconfig, resolve
from understudy.vault import Vault


def test_claude_token_falls_back_to_env(settings):
    # nothing in the vault -> the .env/settings value wins
    assert resolve.claude_token(settings) == settings.claude_oauth_token


def test_claude_token_vault_overrides_env(settings):
    Vault(settings).set("claude_token", "system", {"value": "sk-ant-oat01-FROMVAULT"})
    assert resolve.claude_token(settings) == "sk-ant-oat01-FROMVAULT"


def test_slack_bot_token_vault_overrides_env(settings):
    assert resolve.slack_bot_token(settings) == settings.slack_bot_token
    Vault(settings).set("slack_bot_token", "system", {"value": "xoxb-FROMVAULT"})
    assert resolve.slack_bot_token(settings) == "xoxb-FROMVAULT"


def test_slack_channel_config_overrides_env(settings):
    assert resolve.slack_channel(settings) == settings.slack_channel
    appconfig.set(settings.db_path, "slack_channel", "C0OVERRIDE")
    assert resolve.slack_channel(settings) == "C0OVERRIDE"


def test_slack_enabled_reflects_config(settings):
    assert resolve.slack_enabled(settings) is True
    appconfig.set(settings.db_path, "slack_enabled", "0")
    assert resolve.slack_enabled(settings) is False


def test_effective_read_only_tracks_safety_mode(settings):
    assert resolve.effective_read_only(settings) is True
    appconfig.set_safety_mode(settings.db_path, "read_write")
    assert resolve.effective_read_only(settings) is False
    appconfig.set_safety_mode(settings.db_path, "read_only")
    assert resolve.effective_read_only(settings) is True


def test_status_is_non_secret(settings):
    """The enriched status must redact tokens, never expose them raw."""
    Vault(settings).set("claude_token", "system", {"value": "sk-ant-oat01-SUPERSECRETVALUE"})
    st = resolve.status(settings)
    assert st["claude_configured"] is True
    assert "SUPERSECRETVALUE" not in str(st)      # redacted, not leaked
    assert st["read_only"] is True
    assert st["safety_mode"] == "read_only"


def test_email_recipient_plus_addressing(settings):
    from understudy import appconfig
    appconfig.set(settings.db_path, "email_to", "user@example.com")
    # a tag becomes a +variant of the base
    assert resolve.email_recipient(settings, "job_search") == "user+job_search@example.com"
    # blank tag -> plain base
    assert resolve.email_recipient(settings, "") == "user@example.com"
    # an existing +tag on the base is replaced, not stacked
    appconfig.set(settings.db_path, "email_to", "user+old@example.com")
    assert resolve.email_recipient(settings, "new") == "user+new@example.com"


def test_email_tag_cannot_escape_to_a_third_party(settings):
    """The safety guarantee: whatever the owner types is only ever a +tag on the ONE
    configured address — an '@' or header-injection chars can't redirect the mail."""
    from understudy import appconfig
    appconfig.set(settings.db_path, "email_to", "user@example.com")
    r = resolve.email_recipient(settings, "evil@attacker.com")
    assert r.endswith("@example.com") and "attacker.com" not in r.split("+")[0]
    assert r.startswith("user+")                    # still your inbox
    r2 = resolve.email_recipient(settings, "a\r\nBcc: x@y.com")
    assert "\r" not in r2 and "\n" not in r2 and r2.endswith("@example.com")

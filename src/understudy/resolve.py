"""Understudy — effective runtime values (vault + config over env defaults).

The env (`.env`) provides seed/defaults; the dashboard writes the live values
into the vault (secrets) and config (settings). This module is the one place
that resolves "what is the effective X right now", so agent/slack/safety don't
each reinvent the precedence.

Precedence: vault/DB value if set → environment default.
"""
from __future__ import annotations

import re

from . import appconfig
from .config import Settings
from .vault import Vault


def _vault(settings: Settings) -> Vault:
    return Vault(settings)


def sanitize_email_tag(tag: str) -> str:
    """A Gmail plus-tag reduced to safe local-part characters. This is what keeps
    per-task addressing locked-to-self: whatever the owner types becomes only a TAG
    appended to the one configured base address — it can never contain an ``@`` and
    so can never redirect mail to a third party. Also blocks header-injection chars."""
    return re.sub(r"[^A-Za-z0-9._-]", "", (tag or "").strip())[:64]


def email_enabled_for_task(settings: Settings, task) -> bool:
    """Whether a specific task should email, honoring its per-task override:
    'always' → yes even if the global switch is off (SMTP config still required to
    actually send); 'never' → no even if the global switch is on; 'inherit' (default)
    → follow the global 'Send email notifications' toggle."""
    mode = (getattr(task, "email_mode", "inherit") or "inherit").lower()
    if mode == "always":
        return True
    if mode == "never":
        return False
    return email_config(settings)["enabled"]


def slack_enabled_for_task(settings: Settings, task) -> bool:
    """Whether a task's routine CHANGE/deliverable pings go to Slack, honoring its
    per-task `slack_mode`: 'never' → no (email still gets them; and error/needs-login
    alerts + action approvals are unaffected — those are handled separately). 'inherit'
    (default) → yes, when Slack is configured (the caller already holds the client)."""
    mode = (getattr(task, "slack_mode", "inherit") or "inherit").lower()
    return mode != "never"


def email_recipient(settings: Settings, email_tag: str = "") -> str:
    """Effective owner recipient: the configured base address, or its Gmail plus-variant
    ``<local>+<tag>@<domain>`` when a tag is given (used by the Send Private Emails
    connector). Always a variant of the ONE configured address (never a third party)."""
    base = (email_config(settings)["to"] or "").strip()
    tag = sanitize_email_tag(email_tag)
    if not tag or "@" not in base:
        return base
    local, _, domain = base.partition("@")
    local = local.split("+", 1)[0]  # drop any existing +tag on the base, then add ours
    return f"{local}+{tag}@{domain}"


def claude_token(settings: Settings) -> str:
    return _vault(settings).system_value("claude_token") or settings.claude_oauth_token


def slack_bot_token(settings: Settings) -> str:
    return _vault(settings).system_value("slack_bot_token") or settings.slack_bot_token


def slack_app_token(settings: Settings) -> str:
    return _vault(settings).system_value("slack_app_token") or settings.slack_app_token


def slack_channel(settings: Settings) -> str:
    return appconfig.get(settings.db_path, "slack_channel") or settings.slack_channel


def slack_enabled(settings: Settings) -> bool:
    return appconfig.slack_enabled(settings.db_path, settings)


def email_config(settings: Settings) -> dict:
    """Effective email settings (DB over env) + the app password from the vault.
    Destination is locked to the configured to-address — the only recipient."""
    g = lambda k, d="": appconfig.get(settings.db_path, k, d) or d  # noqa: E731
    port = g("email_smtp_port", str(settings.email_smtp_port))
    user = g("email_smtp_user", settings.email_smtp_user)
    try:  # str.isdigit() is True for unicode superscript/circled digits that int() rejects
        port_num = int(str(port))
    except (ValueError, TypeError):
        port_num = settings.email_smtp_port
    return {
        "enabled": appconfig.get_bool(settings.db_path, "email_enabled", settings.email_enabled),
        "to": g("email_to", settings.email_to),
        "host": g("email_smtp_host", settings.email_smtp_host),
        "port": port_num,
        "user": user,
        "from_addr": g("email_from", settings.email_from) or user,
        "password": _vault(settings).system_value("email_password") or settings.email_password,
    }


def effective_read_only(settings: Settings) -> bool:
    return appconfig.safety_mode(settings.db_path, settings) != "read_write"


def self_edits_allowed(settings: Settings, task) -> bool:
    """Two locks: the global self-edit gate AND this task's own toggle."""
    return appconfig.self_edits_enabled(settings.db_path, settings) and bool(task.allow_self_edits)


def self_edit_daily_limit(settings: Settings, task) -> int:
    """Per-task cap if set, else the global default."""
    if task.max_self_edits_per_day is not None:
        return max(0, int(task.max_self_edits_per_day))
    return appconfig.max_prompt_rewrites_per_day(settings.db_path, settings)


def status(settings: Settings) -> dict:
    """Enriched, non-secret status for the dashboard/doctor — considers the vault."""
    s = settings.status()
    ct, bt, at, ch = (claude_token(settings), slack_bot_token(settings),
                      slack_app_token(settings), slack_channel(settings))
    ec = email_config(settings)
    s.update({
        # Enough to actually send: a to-address, an SMTP host+user, and the app password.
        "email_configured": bool(ec["to"] and ec["host"] and ec["user"] and ec["password"]),
        "safety_mode": appconfig.safety_mode(settings.db_path, settings),
        "read_only": effective_read_only(settings),
        "claude_token": Settings.redact(ct),
        "claude_configured": bool(ct),
        "slack_bot_token": Settings.redact(bt),
        "slack_app_token": Settings.redact(at),
        "slack_channel": ch or "(unset)",
        "slack_enabled": slack_enabled(settings),
        "slack_configured": bool(bt and ch),
    })
    return s

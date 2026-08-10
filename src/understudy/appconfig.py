"""Understudy — operational config stored in the database.

Non-secret settings you change from the dashboard: the global safety mode, the
Slack on/off toggle, the channel, and the hashed dashboard password. Seeded from
the environment on first boot, then the database is authoritative so changes made
in the UI stick without editing a file.

Secrets never live here — they go in the encrypted vault (`vault.py`). The only
sensitive thing stored is the *hash* of the dashboard password (not reversible).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from . import db
from .config import Settings

TRUE = {"1", "true", "yes", "on"}


def get(db_path: Path, key: str, default: Optional[str] = None) -> Optional[str]:
    with db.cursor(db_path) as cur:
        r = cur.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set(db_path: Path, key: str, value) -> None:
    with db.cursor(db_path) as cur:
        cur.execute(
            "INSERT INTO config(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def get_bool(db_path: Path, key: str, default: bool) -> bool:
    v = get(db_path, key, None)
    return default if v is None else v.lower() in TRUE


def seed_defaults(db_path: Path, settings: Settings) -> None:
    """One-time seed from the environment; never overwrites existing values."""
    if get(db_path, "safety_mode") is None:
        set(db_path, "safety_mode", settings.safety_mode)
    if get(db_path, "slack_enabled") is None:
        set(db_path, "slack_enabled", "1")
    if get(db_path, "slack_channel") is None and settings.slack_channel:
        set(db_path, "slack_channel", settings.slack_channel)
    if get(db_path, "self_edits_enabled") is None:
        set(db_path, "self_edits_enabled", "1" if settings.self_edits_enabled else "0")
    if get(db_path, "max_prompt_rewrites_per_day") is None:
        set(db_path, "max_prompt_rewrites_per_day", settings.max_prompt_rewrites_per_day)
    for key, val in (
        ("email_enabled", "1" if settings.email_enabled else "0"),
        ("email_to", settings.email_to),
        ("email_smtp_host", settings.email_smtp_host),
        ("email_smtp_port", str(settings.email_smtp_port)),
        ("email_smtp_user", settings.email_smtp_user),
        ("email_from", settings.email_from),
    ):
        if get(db_path, key) is None and val:
            set(db_path, key, val)


# --- safety mode (global) ------------------------------------------------
def safety_mode(db_path: Path, settings: Settings) -> str:
    return get(db_path, "safety_mode", settings.safety_mode) or "read_only"


def set_safety_mode(db_path: Path, mode: str) -> None:
    if mode not in ("read_only", "read_write"):
        raise ValueError(f"invalid safety mode {mode!r}")
    set(db_path, "safety_mode", mode)


# --- slack ---------------------------------------------------------------
def slack_enabled(db_path: Path, settings: Settings) -> bool:
    return get_bool(db_path, "slack_enabled", True)


# --- self-adaptation (global master gate + inherited daily default) ------
def self_edits_enabled(db_path: Path, settings: Settings) -> bool:
    return get_bool(db_path, "self_edits_enabled", settings.self_edits_enabled)


def set_self_edits_enabled(db_path: Path, on: bool) -> None:
    set(db_path, "self_edits_enabled", "1" if on else "0")


def max_prompt_rewrites_per_day(db_path: Path, settings: Settings) -> int:
    raw = get(db_path, "max_prompt_rewrites_per_day")
    if raw is None:
        return settings.max_prompt_rewrites_per_day
    try:
        return max(0, int(raw))
    except ValueError:
        return settings.max_prompt_rewrites_per_day


def set_max_prompt_rewrites_per_day(db_path: Path, n: int) -> None:
    set(db_path, "max_prompt_rewrites_per_day", max(0, int(n)))


def deliverable_retention_per_task(db_path: Path, settings: Settings) -> int:
    """Newest-N produced files kept per task (0 = keep all). DB overrides the env default."""
    raw = get(db_path, "deliverable_retention_per_task")
    if raw is None:
        return settings.deliverable_retention_per_task
    try:
        return max(0, int(raw))
    except ValueError:
        return settings.deliverable_retention_per_task


def set_deliverable_retention_per_task(db_path: Path, n: int) -> None:
    set(db_path, "deliverable_retention_per_task", max(0, int(n)))


def field_history_keep_per_field(db_path: Path, settings: Settings) -> int:
    """Newest-N journaled values kept per (item, tracked field). DB overrides env."""
    raw = get(db_path, "field_history_keep_per_field")
    if raw is None:
        return settings.field_history_keep_per_field
    try:
        return max(0, int(raw))
    except ValueError:
        return settings.field_history_keep_per_field


def catalog_retention_days(db_path: Path, settings: Settings) -> int:
    """Days after which a GONE, un-annotated catalog row is pruned (0 = keep forever).
    Active rows and any owner-annotated row are always kept. DB overrides the env default."""
    raw = get(db_path, "catalog_retention_days")
    if raw is None:
        return settings.catalog_retention_days
    try:
        return max(0, int(raw))
    except ValueError:
        return settings.catalog_retention_days


def set_catalog_retention_days(db_path: Path, n: int) -> None:
    set(db_path, "catalog_retention_days", max(0, int(n)))


# --- Logins panel: per-user hidden domains (a JSON list under one config key) ---
def hidden_logins(db_path: Path) -> set:
    """Domains the owner has explicitly hidden from the Logins panel. (Built via a set
    comprehension because this module's `set()` is the config-setter, not the builtin.)"""
    raw = get(db_path, "hidden_logins")
    items = []
    if raw:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            items = parsed
    return {str(d) for d in items}


def add_hidden_login(db_path: Path, domain: str) -> None:
    s = hidden_logins(db_path)
    s.add(domain)
    set(db_path, "hidden_logins", json.dumps(sorted(s)))


def remove_hidden_login(db_path: Path, domain: str) -> None:
    s = hidden_logins(db_path)
    s.discard(domain)
    set(db_path, "hidden_logins", json.dumps(sorted(s)))


# --- dashboard password --------------------------------------------------
def email_send_allowlist(db_path: Path) -> "list[str]":
    """Recipients an `email_send` task may email — exact addresses (bob@acme.com) or domains
    (acme.com / @acme.com). EMPTY means NOTHING is allowed: email_send refuses every recipient
    until the owner deliberately configures this (opt-in, safe default)."""
    raw = get(db_path, "email_send_allowlist", "") or ""
    return [e.strip().lower() for e in raw.replace("\n", ",").split(",") if e.strip()]


def set_email_send_allowlist(db_path: Path, entries) -> None:
    if isinstance(entries, str):
        entries = entries.replace("\n", ",").split(",")
    clean = [e.strip().lower() for e in entries if e and e.strip()]
    set(db_path, "email_send_allowlist", ", ".join(dict.fromkeys(clean)))


def recipient_allowed(db_path: Path, recipient: str) -> bool:
    """True only if `recipient` matches the owner's email_send allowlist (exact address or
    its domain). A malformed address or an empty allowlist → False (refused, never sent)."""
    r = (recipient or "").strip().lower()
    if "@" not in r or r.startswith("@") or r.endswith("@"):
        return False
    domain = r.rsplit("@", 1)[1]
    for entry in email_send_allowlist(db_path):
        if entry == r or entry == domain or entry == "@" + domain:
            return True
    return False


def password_is_set(db_path: Path) -> bool:
    return get(db_path, "dashboard_password") is not None


def set_password(db_path: Path, plaintext: str) -> None:
    from werkzeug.security import generate_password_hash
    set(db_path, "dashboard_password", generate_password_hash(plaintext))


def check_password(db_path: Path, plaintext: str) -> bool:
    from werkzeug.security import check_password_hash
    h = get(db_path, "dashboard_password")
    return bool(h) and check_password_hash(h, plaintext)

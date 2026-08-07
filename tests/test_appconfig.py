"""Tests for operational config (DB-backed settings the dashboard changes)."""
from __future__ import annotations

import pytest

from understudy import appconfig


def test_get_set_roundtrip(settings):
    assert appconfig.get(settings.db_path, "k") is None
    appconfig.set(settings.db_path, "k", "v")
    assert appconfig.get(settings.db_path, "k") == "v"


def test_set_overwrites(settings):
    appconfig.set(settings.db_path, "k", "one")
    appconfig.set(settings.db_path, "k", "two")
    assert appconfig.get(settings.db_path, "k") == "two"


def test_get_bool(settings):
    appconfig.set(settings.db_path, "flag", "yes")
    assert appconfig.get_bool(settings.db_path, "flag", False) is True
    appconfig.set(settings.db_path, "flag", "off")
    assert appconfig.get_bool(settings.db_path, "flag", True) is False
    # unset falls back to the provided default
    assert appconfig.get_bool(settings.db_path, "missing", True) is True


def test_seed_defaults_is_one_time(settings):
    appconfig.seed_defaults(settings.db_path, settings)
    assert appconfig.get(settings.db_path, "safety_mode") == "read_only"
    assert appconfig.get(settings.db_path, "slack_enabled") == "1"
    assert appconfig.get(settings.db_path, "slack_channel") == settings.slack_channel
    # a later change must survive a re-seed (never clobbered from env)
    appconfig.set_safety_mode(settings.db_path, "read_write")
    appconfig.seed_defaults(settings.db_path, settings)
    assert appconfig.safety_mode(settings.db_path, settings) == "read_write"


def test_safety_mode_default_and_set(settings):
    # before any write, falls back to the env/settings value
    assert appconfig.safety_mode(settings.db_path, settings) == "read_only"
    appconfig.set_safety_mode(settings.db_path, "read_write")
    assert appconfig.safety_mode(settings.db_path, settings) == "read_write"


def test_set_safety_mode_rejects_bad_value(settings):
    with pytest.raises(ValueError):
        appconfig.set_safety_mode(settings.db_path, "yolo")


def test_slack_enabled_default_true(settings):
    assert appconfig.slack_enabled(settings.db_path, settings) is True
    appconfig.set(settings.db_path, "slack_enabled", "0")
    assert appconfig.slack_enabled(settings.db_path, settings) is False


def test_password_hash_roundtrip(settings):
    assert appconfig.password_is_set(settings.db_path) is False
    appconfig.set_password(settings.db_path, "correct horse")
    assert appconfig.password_is_set(settings.db_path) is True
    assert appconfig.check_password(settings.db_path, "correct horse") is True
    assert appconfig.check_password(settings.db_path, "wrong") is False


def test_password_not_stored_in_clear(settings):
    appconfig.set_password(settings.db_path, "plaintext-pw")
    stored = appconfig.get(settings.db_path, "dashboard_password")
    assert "plaintext-pw" not in stored     # a hash, never the password itself

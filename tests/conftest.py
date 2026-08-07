"""Shared pytest fixtures.

Everything gets a throwaway temp directory and an initialized SQLite DB, so
tests never touch your real data, network, browser, or the Claude CLI.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from understudy import db
from understudy.config import Settings
from understudy.logging_setup import setup_logging
from understudy.models import Task, TaskMode


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    data = tmp_path / "data"
    s = dataclasses.replace(
        Settings(),
        data_dir=data,
        db_path=data / "understudy.db",
        logs_dir=tmp_path / "logs",
        profile_dir=data / "profile",
        tasks_dir=data / "tasks",
        secret_key_file=data / ".secret.key",
        run_lock_path=data / "run.lock",
        mcp_config=tmp_path / ".mcp.json",  # non-existent by default
        safety_mode="read_only",
        claude_oauth_token="sk-ant-oat01-TESTONLYtoken1234",
        slack_bot_token="xoxb-TEST-bot-token-abcd",
        slack_channel="C0TEST0000",
        log_level="WARNING",
        csrf_enabled=False,   # bulk web tests post without tokens; CSRF has its own suite
    )
    s.ensure_dirs()
    setup_logging(s)
    db.init_db(s.db_path)
    return s


@pytest.fixture
def read_write_settings(settings: Settings) -> Settings:
    return dataclasses.replace(settings, safety_mode="read_write")


@pytest.fixture
def sample_task() -> Task:
    return Task(
        name="ebay-messages",
        prompt="Log in and read my eBay messages. Report anything new.",
        schedule="0 * * * *",
        mode=TaskMode.READ,
        capabilities=["web"],
    )


@pytest.fixture
def synced_task(settings: Settings, sample_task: Task) -> Task:
    tid = db.upsert_task(settings.db_path, sample_task)
    return db.get_task(settings.db_path, sample_task.name)

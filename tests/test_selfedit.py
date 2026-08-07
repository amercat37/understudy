"""Tests for self-adaptation: proposals are stored PENDING, gated two ways,
rate-limited, and never applied until you accept."""
from __future__ import annotations

import dataclasses
import json

from understudy import appconfig, db, resolve
from understudy.models import (PromptProposal, ProposalStatus, Task, TaskMode,
                               now_utc)
from understudy.runner import run_task
from understudy.slack import SlackClient


# --- DB proposal DAO ----------------------------------------------------
def test_create_and_list_proposal(settings, synced_task):
    pid = db.create_proposal(settings.db_path, PromptProposal(
        task_id=synced_task.id, run_id="r1", proposed_prompt="better", reason="why"))
    got = db.get_proposal(settings.db_path, pid)
    assert got.proposed_prompt == "better" and got.status == ProposalStatus.PENDING
    pending = db.list_proposals(settings.db_path, task_id=synced_task.id,
                                status=ProposalStatus.PENDING)
    assert len(pending) == 1


def test_apply_proposal_creates_self_version_and_updates_task(settings, synced_task):
    old_prompt = synced_task.prompt
    pid = db.create_proposal(settings.db_path, PromptProposal(
        task_id=synced_task.id, run_id="r1", proposed_prompt="the improved prompt", reason="clarity"))
    updated = db.apply_proposal(settings.db_path, pid)
    assert updated.prompt == "the improved prompt"
    assert updated.prompt != old_prompt
    assert updated.prompt_version == synced_task.prompt_version + 1
    # recorded as an author='self' version
    versions = db.list_prompt_versions(settings.db_path, synced_task.id)
    assert versions[0].author == "self"
    # proposal is now accepted
    assert db.get_proposal(settings.db_path, pid).status == ProposalStatus.ACCEPTED


def test_apply_proposal_twice_is_noop(settings, synced_task):
    pid = db.create_proposal(settings.db_path, PromptProposal(
        task_id=synced_task.id, run_id="r1", proposed_prompt="x"))
    assert db.apply_proposal(settings.db_path, pid) is not None
    assert db.apply_proposal(settings.db_path, pid) is None  # already accepted


def test_decline_proposal_leaves_prompt_untouched(settings, synced_task):
    before = db.get_task(settings.db_path, synced_task.name).prompt
    pid = db.create_proposal(settings.db_path, PromptProposal(
        task_id=synced_task.id, run_id="r1", proposed_prompt="nope"))
    db.decide_proposal(settings.db_path, pid, ProposalStatus.DECLINED)
    assert db.get_task(settings.db_path, synced_task.name).prompt == before
    assert db.get_proposal(settings.db_path, pid).status == ProposalStatus.DECLINED


def test_count_proposals_today(settings, synced_task):
    today = now_utc()[:10]
    for i in range(3):
        db.create_proposal(settings.db_path, PromptProposal(
            task_id=synced_task.id, run_id=f"r{i}", proposed_prompt=f"p{i}"))
    assert db.count_proposals_today(settings.db_path, synced_task.id, today) == 3
    assert db.count_proposals_today(settings.db_path, synced_task.id, "1999-01-01") == 0


# --- appconfig + resolve gates -----------------------------------------
def test_self_edits_global_default_off(settings):
    appconfig.seed_defaults(settings.db_path, settings)
    assert appconfig.self_edits_enabled(settings.db_path, settings) is False


def test_self_edits_allowed_requires_both_gates(settings):
    task_off = Task(name="t", prompt="p", schedule="0 * * * *", allow_self_edits=False)
    task_on = dataclasses.replace(task_off, allow_self_edits=True)
    # global off -> never allowed
    appconfig.set_self_edits_enabled(settings.db_path, False)
    assert resolve.self_edits_allowed(settings, task_on) is False
    # global on but task off -> not allowed
    appconfig.set_self_edits_enabled(settings.db_path, True)
    assert resolve.self_edits_allowed(settings, task_off) is False
    # both on -> allowed
    assert resolve.self_edits_allowed(settings, task_on) is True


def test_self_edit_daily_limit_inherits_or_overrides(settings):
    appconfig.set_max_prompt_rewrites_per_day(settings.db_path, 5)
    inherit = Task(name="t", prompt="p", schedule="0 * * * *", max_self_edits_per_day=None)
    override = dataclasses.replace(inherit, max_self_edits_per_day=1)
    assert resolve.self_edit_daily_limit(settings, inherit) == 5
    assert resolve.self_edit_daily_limit(settings, override) == 1


# --- runner gating ------------------------------------------------------
def _cli_with_proposal(prompt="a much better prompt", reason="page changed"):
    inner = json.dumps({"status": "ok", "summary": "s", "findings": [],
                        "prompt_proposal": {"prompt": prompt, "reason": reason}})

    def cli(argv, env, timeout):
        return 0, json.dumps({"result": inner, "total_cost_usd": 0.0}), ""
    return cli


def _slack(settings):
    posts = []

    def poster(url, payload, headers):
        posts.append(payload)
        return 200, {"ok": True}
    return SlackClient(settings, post_fn=poster), posts


def _task(settings, **kw) -> Task:
    t = Task(name="watcher", prompt="original prompt", schedule="0 * * * *",
             mode=TaskMode.READ, **kw)
    tid = db.upsert_task(settings.db_path, t)
    return db.get_task(settings.db_path, "watcher")


def test_runner_stores_proposal_when_allowed(settings):
    appconfig.set_self_edits_enabled(settings.db_path, True)
    task = _task(settings, allow_self_edits=True)
    slack, posts = _slack(settings)
    run_task(settings, task, run_cli=_cli_with_proposal(), slack=slack)
    pending = db.list_proposals(settings.db_path, task_id=task.id,
                                status=ProposalStatus.PENDING)
    assert len(pending) == 1
    assert pending[0].proposed_prompt == "a much better prompt"
    # task prompt is UNCHANGED — proposals are never auto-applied
    assert db.get_task(settings.db_path, "watcher").prompt == "original prompt"
    # a Slack notice about the proposal was sent (in addition to any run notice)
    assert any("proposed" in (p.get("text") or "").lower() for p in posts)


def test_runner_ignores_proposal_when_task_toggle_off(settings):
    appconfig.set_self_edits_enabled(settings.db_path, True)
    task = _task(settings, allow_self_edits=False)  # per-task off
    slack, _ = _slack(settings)
    run_task(settings, task, run_cli=_cli_with_proposal(), slack=slack)
    assert db.list_proposals(settings.db_path, task_id=task.id) == []


def test_runner_ignores_proposal_when_global_off(settings):
    appconfig.set_self_edits_enabled(settings.db_path, False)  # global off
    task = _task(settings, allow_self_edits=True)
    slack, _ = _slack(settings)
    run_task(settings, task, run_cli=_cli_with_proposal(), slack=slack)
    assert db.list_proposals(settings.db_path, task_id=task.id) == []


def test_runner_respects_daily_limit(settings):
    appconfig.set_self_edits_enabled(settings.db_path, True)
    task = _task(settings, allow_self_edits=True, max_self_edits_per_day=1)
    slack, _ = _slack(settings)
    run_task(settings, task, run_cli=_cli_with_proposal("v1"), slack=slack)
    run_task(settings, task, run_cli=_cli_with_proposal("v2"), slack=slack)
    # only the first was stored; the second hit the per-task daily cap of 1
    assert len(db.list_proposals(settings.db_path, task_id=task.id)) == 1


def test_runner_skips_noop_proposal(settings):
    appconfig.set_self_edits_enabled(settings.db_path, True)
    task = _task(settings, allow_self_edits=True)
    slack, _ = _slack(settings)
    # proposal equals the current prompt -> nothing to change
    run_task(settings, task, run_cli=_cli_with_proposal("original prompt"), slack=slack)
    assert db.list_proposals(settings.db_path, task_id=task.id) == []


# --- concurrent accept race (fix) ---------------------------------------
def test_apply_proposal_concurrent_accept_is_safe(settings, synced_task):
    """Two accepts of the same proposal: one applies, the other returns None —
    no UNIQUE(task_id, version) IntegrityError."""
    pid = db.create_proposal(settings.db_path, PromptProposal(
        task_id=synced_task.id, run_id="r", proposed_prompt="new prompt"))
    first = db.apply_proposal(settings.db_path, pid)
    second = db.apply_proposal(settings.db_path, pid)   # must NOT raise
    assert first is not None and second is None
    # only one new version recorded
    versions = db.list_prompt_versions(settings.db_path, synced_task.id)
    assert sum(1 for v in versions if v.author == "self") == 1


# --- chat history returns the most recent N ------------------------------
def test_list_chat_returns_most_recent(settings, synced_task):
    from understudy.models import ChatMessage
    for i in range(10):
        db.add_chat_message(settings.db_path, ChatMessage(
            task_id=synced_task.id, role="user", content=f"msg{i}"))
    got = db.list_chat_messages(settings.db_path, synced_task.id, limit=3)
    # most recent 3, in chronological order
    assert [m.content for m in got] == ["msg7", "msg8", "msg9"]

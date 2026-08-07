"""Tests for the interactive Slack listener — pure handler, no socket/network."""
from __future__ import annotations

import dataclasses

from understudy import db, slackbot
from understudy.models import (PendingAction, PendingActionStatus, PromptProposal,
                               ProposalStatus)
from understudy.slack import (SlackClient, build_proposal_blocks, notify_proposal)


def _payload(action_id, value, channel="C0X", ts="1699.0001", user="U42"):
    return {
        "type": "block_actions",
        "user": {"id": user, "username": "owner"},
        "channel": {"id": channel},
        "container": {"channel_id": channel, "message_ts": ts},
        "actions": [{"action_id": action_id, "value": str(value)}],
    }


# --- parse_action -------------------------------------------------------
def test_parse_action_valid():
    a = slackbot.parse_action(_payload("proposal_accept", 7))
    assert a == {"action_id": "proposal_accept", "proposal_id": 7,
                 "channel": "C0X", "ts": "1699.0001", "user": "U42"}


def test_parse_action_ignores_other_types():
    assert slackbot.parse_action({"type": "view_submission"}) is None
    assert slackbot.parse_action(_payload("some_other_button", 1)) is None
    assert slackbot.parse_action({"type": "block_actions", "actions": []}) is None


def test_parse_action_bad_value():
    assert slackbot.parse_action(_payload("proposal_accept", "not-a-number")) is None


# --- apply_action -------------------------------------------------------
def _proposal(settings, task, prompt="new improved prompt", reason="page changed"):
    pid = db.create_proposal(settings.db_path, PromptProposal(
        task_id=task.id, run_id="r1", proposed_prompt=prompt, reason=reason))
    return pid


def test_apply_action_accept_applies(settings, synced_task):
    pid = _proposal(settings, synced_task)
    res = slackbot.apply_action(settings, {"action_id": "proposal_accept",
                                           "proposal_id": pid, "user": "U1"})
    assert res["outcome"] == "accepted"
    t = db.get_task(settings.db_path, synced_task.name)
    assert t.prompt == "new improved prompt"
    assert db.list_prompt_versions(settings.db_path, t.id)[0].author == "self"
    assert db.get_proposal(settings.db_path, pid).status == ProposalStatus.ACCEPTED


def test_apply_action_decline_marks_declined(settings, synced_task):
    before = db.get_task(settings.db_path, synced_task.name).prompt
    pid = _proposal(settings, synced_task)
    res = slackbot.apply_action(settings, {"action_id": "proposal_decline",
                                           "proposal_id": pid, "user": "U1"})
    assert res["outcome"] == "declined"
    assert db.get_task(settings.db_path, synced_task.name).prompt == before
    assert db.get_proposal(settings.db_path, pid).status == ProposalStatus.DECLINED


def test_apply_action_missing_proposal(settings):
    res = slackbot.apply_action(settings, {"action_id": "proposal_accept",
                                           "proposal_id": 999, "user": "U1"})
    assert res["outcome"] == "missing"


def test_apply_action_already_decided_is_idempotent(settings, synced_task):
    pid = _proposal(settings, synced_task)
    slackbot.apply_action(settings, {"action_id": "proposal_accept", "proposal_id": pid, "user": "U1"})
    # a second click (e.g. someone else) does nothing
    res = slackbot.apply_action(settings, {"action_id": "proposal_accept", "proposal_id": pid, "user": "U2"})
    assert res["outcome"] == "already"


# --- handle_interaction (edits the message via slack.update) ------------
class _CaptureSlack(SlackClient):
    pass


def _capturing_slack(settings):
    calls = []

    def post_fn(url, payload, headers):
        calls.append((url, payload))
        return 200, {"ok": True}

    return SlackClient(settings, post_fn=post_fn), calls


def test_handle_interaction_accepts_and_updates_message(settings, synced_task):
    pid = _proposal(settings, synced_task)
    slack, calls = _capturing_slack(settings)
    out = slackbot.handle_interaction(settings, _payload("proposal_accept", pid), slack)
    assert out == {"handled": True, "outcome": "accepted", "proposal_id": pid}
    # it edited the original message (chat.update) with the outcome text
    assert any(url.endswith("chat.update") for url, _ in calls)
    _, payload = next((u, p) for u, p in calls if u.endswith("chat.update"))
    assert payload["channel"] == "C0X" and payload["ts"] == "1699.0001"
    assert "Accepted" in payload["text"]
    assert payload["blocks"] == []  # buttons removed


def test_handle_interaction_ignores_unrelated(settings):
    slack, calls = _capturing_slack(settings)
    out = slackbot.handle_interaction(settings, {"type": "view_submission"}, slack)
    assert out["handled"] is False
    assert calls == []


# --- is_configured ------------------------------------------------------
def test_is_configured_true_with_app_token(settings):
    s = dataclasses.replace(settings, slack_app_token="xapp-TEST")
    assert slackbot.is_configured(s) is True


def test_is_configured_false_without_app_token(settings):
    # fixture has bot token + channel but no app token
    assert slackbot.is_configured(settings) is False


def test_run_listener_noop_when_unconfigured(settings):
    # must return immediately (no socket) when there's no app token
    slackbot.run_listener(settings)  # should not raise or block


# --- message building ---------------------------------------------------
def test_build_proposal_blocks_has_buttons_with_id(settings, synced_task):
    pid = _proposal(settings, synced_task)
    proposal = db.get_proposal(settings.db_path, pid)
    text, blocks = build_proposal_blocks("ebay-messages", proposal)
    actions = [b for b in blocks if b["type"] == "actions"][0]
    ids = {e["action_id"]: e["value"] for e in actions["elements"]}
    assert ids == {"proposal_accept": str(pid), "proposal_decline": str(pid)}


def test_notify_proposal_interactive_posts_blocks(settings, synced_task):
    pid = _proposal(settings, synced_task)
    proposal = db.get_proposal(settings.db_path, pid)
    slack, calls = _capturing_slack(settings)
    notify_proposal(slack, "ebay-messages", proposal, interactive=True)
    _, payload = calls[0]
    assert "blocks" in payload and any(b["type"] == "actions" for b in payload["blocks"])


def test_notify_proposal_plain_when_not_interactive(settings, synced_task):
    pid = _proposal(settings, synced_task)
    proposal = db.get_proposal(settings.db_path, pid)
    slack, calls = _capturing_slack(settings)
    notify_proposal(slack, "ebay-messages", proposal, interactive=False)
    _, payload = calls[0]
    assert "blocks" not in payload  # plain text, no buttons


# --- write-action approvals: parse / approve / decline / run -------------
def _pending(settings, task, desc="post a note", cap="slack_write"):
    return db.create_pending_action(settings.db_path, PendingAction(
        task_id=task.id, run_id="r1", capability=cap, description=desc))


def _approved_count(settings, task):
    return len(db.list_pending_actions(settings.db_path, task_id=task.id,
                                       status=PendingActionStatus.APPROVED))


def test_parse_action_write_buttons_yield_task_name():
    for aid in ("actions_approve", "actions_decline", "actions_run"):
        a = slackbot.parse_action(_payload(aid, "qa-slack-write"))
        assert a["task_name"] == "qa-slack-write" and a["action_id"] == aid
        assert "proposal_id" not in a


def test_parse_action_write_button_needs_a_value():
    assert slackbot.parse_action(_payload("actions_approve", "")) is None


def test_apply_actions_approve_marks_approved_and_offers_run(settings, synced_task):
    _pending(settings, synced_task)
    res = slackbot.apply_action(settings, {"action_id": "actions_approve",
                                           "task_name": synced_task.name, "user": "U1"})
    assert res["outcome"] == "approved"
    run_btns = [e for b in res["blocks"] if b["type"] == "actions"
                for e in b["elements"] if e["action_id"] == "actions_run"]
    assert run_btns and run_btns[0]["value"] == synced_task.name
    assert _approved_count(settings, synced_task) == 1  # DB reflects the approval


def test_apply_actions_decline_marks_declined_and_clears_buttons(settings, synced_task):
    _pending(settings, synced_task)
    res = slackbot.apply_action(settings, {"action_id": "actions_decline",
                                           "task_name": synced_task.name, "user": "U1"})
    assert res["outcome"] == "declined" and res["blocks"] == []
    assert _approved_count(settings, synced_task) == 0
    assert len(db.list_pending_actions(settings.db_path, task_id=synced_task.id,
                                       status=PendingActionStatus.DECLINED)) == 1


def test_apply_actions_approve_when_nothing_pending_is_idempotent(settings, synced_task):
    res = slackbot.apply_action(settings, {"action_id": "actions_approve",
                                           "task_name": synced_task.name, "user": "U1"})
    assert res["outcome"] == "already"


def test_apply_actions_unknown_task(settings):
    res = slackbot.apply_action(settings, {"action_id": "actions_approve",
                                           "task_name": "ghost", "user": "U1"})
    assert res["outcome"] == "missing"


def test_handle_interaction_approve_updates_message_with_run_button(settings, synced_task):
    _pending(settings, synced_task)
    slack, calls = _capturing_slack(settings)
    out = slackbot.handle_interaction(settings, _payload("actions_approve", synced_task.name), slack)
    assert out == {"handled": True, "outcome": "approved", "task_name": synced_task.name}
    _, payload = next((u, p) for u, p in calls if u.endswith("chat.update"))
    run_ids = [e["action_id"] for b in payload["blocks"] if b["type"] == "actions"
               for e in b["elements"]]
    assert "actions_run" in run_ids   # the Run-approved button is now reachable in Slack


def test_handle_interaction_run_shows_running_then_result(settings, synced_task):
    slack, calls = _capturing_slack(settings)
    seen = {}

    def fake_run(s, name):
        seen["name"] = name
        return {"ok": True, "run_id": "ex9", "status": "ok", "summary": "did 1", "count": 1}

    out = slackbot.handle_interaction(settings, _payload("actions_run", synced_task.name),
                                      slack, run_fn=fake_run)
    assert out == {"handled": True, "outcome": "ran", "task_name": synced_task.name}
    assert seen["name"] == synced_task.name
    updates = [p for u, p in calls if u.endswith("chat.update")]
    assert len(updates) == 2                       # "running…" then the result
    assert "Running" in updates[0]["text"] and updates[0]["blocks"] == []
    assert "Ran 1" in updates[1]["text"] and updates[1]["blocks"] == []


def test_handle_interaction_run_reports_no_approved(settings, synced_task):
    slack, calls = _capturing_slack(settings)

    def fake_run(s, name):
        return {"ok": False, "error": "no approved actions to run", "count": 0}

    out = slackbot.handle_interaction(settings, _payload("actions_run", synced_task.name),
                                      slack, run_fn=fake_run)
    assert out["outcome"] == "run_failed"
    last = [p for u, p in calls if u.endswith("chat.update")][-1]
    assert "Nothing to run" in last["text"]


def test_handle_interaction_run_survives_a_crashing_run(settings, synced_task):
    slack, calls = _capturing_slack(settings)

    def boom(s, name):
        raise RuntimeError("kaboom")

    # A broken run must be caught (the listener must never die) and reported.
    out = slackbot.handle_interaction(settings, _payload("actions_run", synced_task.name),
                                      slack, run_fn=boom)
    assert out["outcome"] == "run_failed"
    last = [p for u, p in calls if u.endswith("chat.update")][-1]
    assert "Couldn't run" in last["text"]


def test_handle_interaction_run_warns_when_action_did_not_complete(settings, synced_task):
    """A run can finish (ok=True) yet the action not go through (could_not_check).
    The Slack result must warn, not show a misleading green check."""
    slack, calls = _capturing_slack(settings)

    def fake_run(s, name):
        return {"ok": True, "run_id": "x", "status": "could_not_check",
                "summary": "no slack_write tool bound", "count": 1}

    out = slackbot.handle_interaction(settings, _payload("actions_run", synced_task.name),
                                      slack, run_fn=fake_run)
    assert out["outcome"] == "ran"
    last = [p for u, p in calls if u.endswith("chat.update")][-1]
    assert ":warning:" in last["text"] and "could_not_check" in last["text"]
    assert ":white_check_mark:" not in last["text"]


def test_approve_approves_the_whole_batch(settings, synced_task):
    """One Approve tap approves every pending action for the task (batch model)."""
    for i in range(3):
        _pending(settings, synced_task, desc=f"batch action {i}")
    res = slackbot.apply_action(settings, {"action_id": "actions_approve",
                                           "task_name": synced_task.name, "user": "U1"})
    assert res["outcome"] == "approved"
    assert _approved_count(settings, synced_task) == 3

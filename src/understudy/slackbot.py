"""Understudy — interactive Slack listener (Socket Mode).

Lets you act on two kinds of message straight from Slack, without opening the
dashboard. It uses **Socket Mode**: Slack connects to us over an outbound
WebSocket (the ``xapp-`` app token), so there's no public URL and nothing to
expose — a good fit for a localhost-only app.

Two interactive flows
----------------------
* **Prompt proposals** — Accept/Decline a self-proposed prompt change (applies via
  ``db.apply_proposal`` / ``db.decide_proposal``).
* **Write-action approvals** — a write task's planned actions. This mirrors the
  dashboard's confirm-before-irreversible **two step**: **Approve** marks the batch
  approved (nothing runs), then a **Run approved** button carries it out in one
  execute run (``control.run_approved``). Both steps are reachable from the phone.

On every click we edit the original message to show the outcome (and, after Approve,
to offer Run approved) — so an action can't be taken twice from a stale message.

Trust model (v1): anyone in your private channel may click. Slack authenticates the
socket via the app token; there's no public endpoint. A per-user approver allowlist
is the natural next hardening step now that buttons can trigger *writes*.

The interaction handling is pure and injectable (`handle_interaction` takes a Slack
client and an optional run function), so it's fully unit-tested without a socket, the
network, or a real run. Only ``run_listener`` touches ``slack_sdk`` (lazy-imported).
"""
from __future__ import annotations

import threading
from typing import Callable, Optional

from . import control, db, resolve
from .config import Settings
from .logging_setup import get_logger
from .models import PendingActionStatus, ProposalStatus
from .slack import (ACTIONS_APPROVE, ACTIONS_DECLINE, ACTIONS_RUN, SlackClient,
                    build_approved_blocks, make_slack, slack_escape)

log = get_logger("slackbot")

ACCEPT = "proposal_accept"
DECLINE = "proposal_decline"
_PROPOSAL_IDS = (ACCEPT, DECLINE)
_ACTION_IDS = (ACTIONS_APPROVE, ACTIONS_DECLINE, ACTIONS_RUN)

# run_fn(settings, task_name) -> result dict (defaults to control.run_approved)
RunFn = Callable[[Settings, str], dict]


def parse_action(payload: dict) -> Optional[dict]:
    """Pull the bits we care about out of a Slack block_actions payload.

    Proposal buttons yield ``proposal_id`` (int); write-action buttons yield
    ``task_name`` (str). Returns the parsed dict, or None if it isn't one of our
    buttons. Dispatch elsewhere is by ``action_id``, so the shape stays minimal."""
    if payload.get("type") != "block_actions":
        return None
    actions = payload.get("actions") or []
    if not actions:
        return None
    action = actions[0]
    action_id = action.get("action_id")
    container = payload.get("container") or {}
    channel = (payload.get("channel") or {}).get("id") or container.get("channel_id", "")
    ts = container.get("message_ts") or (payload.get("message") or {}).get("ts", "")
    user = (payload.get("user") or {}).get("id", "")
    common = {"action_id": action_id, "channel": channel, "ts": ts, "user": user}
    if action_id in _PROPOSAL_IDS:
        try:
            pid = int(action.get("value"))
        except (TypeError, ValueError):
            return None
        return {"proposal_id": pid, **common}
    if action_id in _ACTION_IDS:
        name = action.get("value") or ""
        if not name:
            return None
        return {"task_name": str(name), **common}
    return None


def _apply_proposal(settings: Settings, action: dict) -> dict:
    """DB work for a prompt-proposal Accept/Decline. Returns {outcome, text}."""
    pid = action["proposal_id"]
    who = f" by <@{action['user']}>" if action.get("user") else ""
    proposal = db.get_proposal(settings.db_path, pid)
    if proposal is None:
        return {"outcome": "missing", "text": ":grey_question: That proposal no longer exists."}
    if proposal.status != ProposalStatus.PENDING:
        return {"outcome": "already",
                "text": f":information_source: Already {proposal.status.value} — no change."}
    if action["action_id"] == ACCEPT:
        updated = db.apply_proposal(settings.db_path, pid)
        if not updated:  # raced with another click
            return {"outcome": "already", "text": ":information_source: Already handled — no change."}
        return {"outcome": "accepted",
                "text": f":white_check_mark: *Accepted*{who} — it's now the task's prompt (v{updated.prompt_version})."}
    db.decide_proposal(settings.db_path, pid, ProposalStatus.DECLINED)
    return {"outcome": "declined",
            "text": f":no_entry_sign: *Declined*{who}. The prompt is unchanged."}


def _decide_all(settings: Settings, task_id: int, status: PendingActionStatus) -> int:
    """Move every still-PENDING action for a task to `status`; return how many."""
    n = 0
    for a in db.list_pending_actions(settings.db_path, task_id=task_id,
                                     status=PendingActionStatus.PENDING):
        if db.decide_pending_action(settings.db_path, a.id, status):
            n += 1
    return n


def _apply_actions(settings: Settings, action: dict) -> dict:
    """DB work for a write-action Approve/Decline. Returns {outcome, text, blocks}.
    (The Run button is handled in `handle_interaction`, not here — it performs work.)"""
    name = action["task_name"]
    who = f" by <@{action['user']}>" if action.get("user") else ""
    task = db.get_task(settings.db_path, name)
    if task is None:
        return {"outcome": "missing", "blocks": [],
                "text": f":grey_question: Task '{slack_escape(name)}' no longer exists."}

    if action["action_id"] == ACTIONS_APPROVE:
        n = _decide_all(settings, task.id, PendingActionStatus.APPROVED)
        approved_now = db.list_pending_actions(settings.db_path, task_id=task.id,
                                               status=PendingActionStatus.APPROVED)
        if not approved_now:
            return {"outcome": "already", "blocks": [],
                    "text": f":information_source: Nothing to approve for *{slack_escape(name)}* — already handled."}
        fallback, blocks = build_approved_blocks(name, len(approved_now), who)
        return {"outcome": "approved", "text": fallback, "blocks": blocks}

    # decline
    n = _decide_all(settings, task.id, PendingActionStatus.DECLINED)
    return {"outcome": "declined", "blocks": [],
            "text": f":no_entry_sign: *Declined*{who} {n} action(s) for *{slack_escape(name)}*. Nothing was done."}


def apply_action(settings: Settings, action: dict) -> dict:
    """Do the DB work for one parsed Approve/Decline action (not Run). Dispatch is by
    ``action_id`` so callers can pass a minimal dict."""
    if action["action_id"] in _ACTION_IDS:
        return _apply_actions(settings, action)
    return _apply_proposal(settings, action)


def _run_result_text(name: str, result: dict) -> str:
    safe = slack_escape(name)
    if result.get("ok"):
        n = result.get("count", 0)
        status = str(result.get("status", ""))
        summ = slack_escape(str(result.get("summary") or ""))[:280]
        tail = f" — {summ}" if summ else ""
        # The run finished, but "finished" isn't "succeeded": a could_not_check /
        # error / blocked outcome means the action didn't actually go through. Only a
        # clean status earns the check mark; otherwise warn, honestly.
        if status in ("ok", "no_change"):
            return f":white_check_mark: Ran {n} approved action(s) for *{safe}*{tail}"
        return (f":warning: Ran {n} approved action(s) for *{safe}*, but the outcome was "
                f"*{slack_escape(status)}* — the action may not have gone through{tail}")
    err = str(result.get("error") or "the run failed")
    if result.get("count") == 0 or "no approved" in err:
        return f":information_source: Nothing to run for *{safe}* — no approved actions remained."
    return f":warning: Couldn't run approved action(s) for *{safe}*: {slack_escape(err)[:200]}"


def _handle_run(settings: Settings, action: dict, slack: SlackClient, run_fn: RunFn) -> dict:
    """The 'Run approved' button: show 'running…', carry out the approved batch, then
    show the outcome. Runs synchronously in whatever thread calls this — the listener
    dispatches it off the socket thread so a long agent run never blocks Slack."""
    name = action["task_name"]
    who = f" by <@{action['user']}>" if action.get("user") else ""
    ch, ts = action.get("channel"), action.get("ts")
    if ch and ts:  # clear the buttons immediately so it can't be double-run
        slack.update(ch, ts,
                     f":hourglass_flowing_sand: Running approved action(s) for *{slack_escape(name)}*{who}…", [])
    try:
        result = run_fn(settings, name)
    except Exception as exc:  # a broken run must not kill the listener
        log.exception("slack run-approved failed for task=%s", name)
        result = {"ok": False, "error": str(exc)}
    if ch and ts:
        slack.update(ch, ts, _run_result_text(name, result), [])
    log.info("slack run-approved: task=%s ok=%s status=%s",
             name, result.get("ok"), result.get("status"))
    return {"handled": True, "outcome": "ran" if result.get("ok") else "run_failed",
            "task_name": name}


def handle_interaction(settings: Settings, payload: dict, slack: SlackClient,
                       run_fn: Optional[RunFn] = None) -> dict:
    """Parse → apply → edit the Slack message. `run_fn` (defaults to
    `control.run_approved`) is injected so tests never trigger a real run."""
    action = parse_action(payload)
    if action is None:
        return {"handled": False, "reason": "not one of our buttons"}
    if action["action_id"] == ACTIONS_RUN:
        return _handle_run(settings, action, slack, run_fn or control.run_approved)
    result = apply_action(settings, action)
    if action.get("channel") and action.get("ts"):
        slack.update(action["channel"], action["ts"], result["text"], result.get("blocks"))
    out = {"handled": True, "outcome": result["outcome"]}
    if "proposal_id" in action:
        out["proposal_id"] = action["proposal_id"]
    else:
        out["task_name"] = action["task_name"]
    log.info("slack interaction: action=%s target=%s outcome=%s user=%s",
             action["action_id"], out.get("proposal_id", out.get("task_name")),
             result["outcome"], action.get("user"))
    return out


def is_configured(settings: Settings) -> bool:
    """Interactive Slack needs the app token, a bot token/channel, and Slack on."""
    return bool(
        resolve.slack_app_token(settings)
        and resolve.slack_bot_token(settings)
        and resolve.slack_channel(settings)
        and resolve.slack_enabled(settings)
    )


def run_listener(settings: Settings) -> None:
    """Connect to Slack over Socket Mode and dispatch button clicks. Blocks.

    No-op (logs and returns) when interactive Slack isn't configured, so the
    entrypoint can always launch it without a guard."""
    if not is_configured(settings):
        log.info("interactive Slack not configured (need app token + bot token + channel + enabled); "
                 "listener not started")
        return

    # Lazy import so the module loads (and unit tests run) without slack_sdk.
    from slack_sdk import WebClient
    from slack_sdk.socket_mode import SocketModeClient
    from slack_sdk.socket_mode.request import SocketModeRequest
    from slack_sdk.socket_mode.response import SocketModeResponse

    app_token = resolve.slack_app_token(settings)
    bot_token = resolve.slack_bot_token(settings)
    slack = make_slack(settings)
    sm = SocketModeClient(app_token=app_token, web_client=WebClient(token=bot_token))

    def _on_request(client: "SocketModeClient", req: "SocketModeRequest") -> None:
        # Ack first (Slack requires an ack within 3s), then do the work in a daemon
        # thread — a 'Run approved' click can take minutes (an agent execute run), and
        # must not block the socket or delay the ack.
        client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        if req.type != "interactive":
            return

        def _work() -> None:
            try:
                handle_interaction(settings, req.payload, slack)
            except Exception:
                log.exception("failed to handle slack interaction")

        threading.Thread(target=_work, daemon=True).start()

    sm.socket_mode_request_listeners.append(_on_request)
    log.info("interactive Slack listener connecting (Socket Mode)…")
    sm.connect()
    log.info("interactive Slack listener connected; waiting for button clicks")
    threading.Event().wait()  # block forever; the SDK reconnects on drop

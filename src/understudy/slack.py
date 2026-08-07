"""Understudy — Slack notifications.

Phase 1 is post-only: Understudy uses the bot token (``chat:write``) to send you
findings and "re-login needed" alerts in your private ``#understudy`` channel.
The bot must be a member of that channel (``/invite @Understudy``).

Interactive approvals (buttons via Socket Mode, using the app token) are Phase 3
and deliberately not wired here — read-only Understudy has nothing to approve.

The HTTP POST is injected (``post_fn``) so tests never touch the network.
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

from .config import Settings
from .logging_setup import get_logger
from .models import Run, RunStatus

log = get_logger("slack")

# post_fn(url, payload_dict, headers) -> (status_code, response_dict)
PostFn = Callable[[str, dict, dict], "tuple[int, dict]"]

_API = "https://slack.com/api/chat.postMessage"
_UPDATE_API = "https://slack.com/api/chat.update"


def slack_escape(text: str) -> str:
    """Escape Slack's control characters so UNTRUSTED (page/agent-reported) content
    can't inject a live mention (`<!channel>`, `<@U…>`), a masked/phishing link
    (`<url|text>`), or other markup into a notification. Slack renders the escaped
    `&amp;`/`&lt;`/`&gt;` back to literal `& < >` on display, so the text reads the
    same — it just can't act. Apply only to Slack text, never email."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _default_post(url: str, payload: dict, headers: dict) -> "tuple[int, dict]":
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:  # nosec - fixed Slack URL
        body = resp.read().decode("utf-8")
        try:
            return resp.status, json.loads(body)
        except json.JSONDecodeError:
            return resp.status, {"ok": False, "error": "non-json response", "raw": body[:200]}


@dataclass
class SlackClient:
    settings: Settings
    post_fn: PostFn = _default_post
    enabled: bool = True   # the dashboard's global Slack on/off toggle

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.settings.slack_bot_token}",
            "Content-Type": "application/json; charset=utf-8",
        }

    def post(self, text: str, blocks: Optional[list] = None) -> bool:
        if not self.enabled:
            log.info("slack notifications disabled; skipping post")
            return False
        if not self.settings.slack_configured():
            log.warning("slack not configured (bot token/channel missing); skipping post")
            return False
        payload = {"channel": self.settings.slack_channel, "text": text}
        if blocks:
            payload["blocks"] = blocks
        try:
            status, resp = self.post_fn(_API, payload, self._headers())
        except Exception as exc:  # network error, DNS, etc.
            log.error("slack post failed: %s", exc)
            return False
        if status != 200 or not resp.get("ok"):
            log.error("slack rejected post: http=%s error=%s", status, resp.get("error"))
            return False
        log.info("slack posted to %s (%d chars)", self.settings.slack_channel, len(text))
        return True

    def update(self, channel: str, ts: str, text: str, blocks: Optional[list] = None) -> bool:
        """Edit a previously-posted message (used after a button click). Not gated
        by the on/off toggle — it's a response to a user action, not a new alert."""
        if not self.settings.slack_configured():
            return False
        payload = {"channel": channel, "ts": ts, "text": text}
        payload["blocks"] = blocks or []  # empty list clears old blocks (removes buttons)
        try:
            status, resp = self.post_fn(_UPDATE_API, payload, self._headers())
        except Exception as exc:
            log.error("slack update failed: %s", exc)
            return False
        if status != 200 or not resp.get("ok"):
            log.error("slack rejected update: http=%s error=%s", status, resp.get("error"))
            return False
        return True


def make_slack(settings: Settings) -> SlackClient:
    """Build a SlackClient using the effective (vault/config) token, channel, and
    on/off toggle — the factory used everywhere outside tests."""
    import dataclasses

    from . import resolve
    eff = dataclasses.replace(
        settings,
        slack_bot_token=resolve.slack_bot_token(settings),
        slack_channel=resolve.slack_channel(settings),
    )
    return SlackClient(eff, enabled=resolve.slack_enabled(settings))


def build_proposal_blocks(task_name: str, proposal) -> "tuple[str, list]":
    """Block Kit message for a pending proposal, with Accept/Decline buttons.

    The buttons carry the proposal id in their `value`; the Socket Mode listener
    (slackbot.py) reads it on click. Returns (fallback_text, blocks)."""
    # Both fields are agent-controlled. Slack rejects any section whose text
    # exceeds 3000 chars, which would drop the whole proposal message — so bound
    # the reason (it shares the header) and the body well under that limit.
    raw_reason = (getattr(proposal, "reason", "") or "").strip()
    if len(raw_reason) > 2500:
        raw_reason = raw_reason[:2500] + "…"
    # `reason` is agent-authored → escape it (it sits in the header mrkdwn). The
    # prompt `body` goes in a ``` code fence below, where Slack does not activate
    # mentions/links, so it's left readable as-is.
    reason = f"\n_Why:_ {slack_escape(raw_reason)}" if raw_reason else ""
    body = (proposal.proposed_prompt or "").strip()
    if len(body) > 2800:
        body = body[:2800] + "…"
    task_name = slack_escape((task_name or "")[:200])   # header, under Slack's section cap
    header = f":sparkles: *{task_name}* proposed a prompt improvement.{reason}"
    fallback = f":sparkles: {task_name} proposed a prompt improvement — review it."
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header}},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"```{body}```"}},
        {"type": "actions", "block_id": f"proposal:{proposal.id}", "elements": [
            {"type": "button", "action_id": "proposal_accept", "style": "primary",
             "text": {"type": "plain_text", "text": "Accept"}, "value": str(proposal.id),
             "confirm": {
                 "title": {"type": "plain_text", "text": "Accept this prompt?"},
                 "text": {"type": "plain_text", "text": "It becomes the task's prompt (a new version)."},
                 "confirm": {"type": "plain_text", "text": "Accept"},
                 "deny": {"type": "plain_text", "text": "Cancel"}}},
            {"type": "button", "action_id": "proposal_decline",
             "text": {"type": "plain_text", "text": "Decline"}, "value": str(proposal.id)},
        ]},
    ]
    return fallback, blocks


def notify_proposal(client: SlackClient, task_name: str, proposal, interactive: bool = False) -> bool:
    """Tell you a task proposed an improved prompt that's waiting for review.

    When `interactive` (a Socket Mode listener is configured), the message carries
    Accept/Decline buttons; otherwise it's plain text pointing to the dashboard."""
    if interactive and getattr(proposal, "id", None):
        text, blocks = build_proposal_blocks(task_name, proposal)
        return client.post(text, blocks)
    reason = f" — {proposal.reason}" if getattr(proposal, "reason", "") else ""
    return client.post(
        f":sparkles: *{task_name}* proposed a prompt improvement{reason}. "
        f"Review it on the task's page and accept or decline — nothing changes until you do."
    )


# --- write-action approvals (Slack, same confirm-before-irreversible two-step as the
#     dashboard: Approve marks them approved, then a separate "Run approved" carries them
#     out — both reachable from the phone). The task NAME rides in each button's value. ---

ACTIONS_APPROVE = "actions_approve"
ACTIONS_DECLINE = "actions_decline"
ACTIONS_RUN = "actions_run"


def _action_lines(actions: list) -> str:
    lines = []
    for a in actions[:8]:
        flag = " — _irreversible_" if getattr(a, "irreversible", True) else ""
        cap = f" `{slack_escape(a.capability)}`" if getattr(a, "capability", "") else ""
        lines.append(f"• {slack_escape(a.description)}{cap}{flag}")
    if len(actions) > 8:
        lines.append(f"…and {len(actions) - 8} more.")
    return "\n".join(lines) or "•"


def build_action_blocks(task_name: str, actions: list) -> "tuple[str, list]":
    """Block Kit message for a write task's PENDING actions, with Approve/Decline
    buttons. Approving marks them approved (nothing runs yet); a follow-up 'Run
    approved' button then carries them out. Returns (fallback_text, blocks)."""
    safe = slack_escape((task_name or "")[:200])
    n = len(actions)
    header = (f":lock: *{safe}* planned {n} write action(s) that need your approval. "
              f"Nothing has run — this task holds no write tools until you approve.")
    fallback = f":lock: {safe} planned {n} write action(s) — approve or decline."
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header}},
        {"type": "section", "text": {"type": "mrkdwn", "text": _action_lines(actions)}},
        {"type": "actions", "block_id": f"actions:{task_name}"[:255], "elements": [
            {"type": "button", "action_id": ACTIONS_APPROVE, "style": "primary",
             "text": {"type": "plain_text", "text": f"Approve {n}"}, "value": task_name,
             "confirm": {
                 "title": {"type": "plain_text", "text": "Approve these actions?"},
                 "text": {"type": "plain_text",
                          "text": "They're marked approved. Nothing runs until you tap “Run approved”."},
                 "confirm": {"type": "plain_text", "text": "Approve"},
                 "deny": {"type": "plain_text", "text": "Cancel"}}},
            {"type": "button", "action_id": ACTIONS_DECLINE, "style": "danger",
             "text": {"type": "plain_text", "text": "Decline"}, "value": task_name},
        ]},
    ]
    return fallback, blocks


def build_approved_blocks(task_name: str, n: int, who: str = "") -> "tuple[str, list]":
    """Message shown after Approve: the batch is approved; offer a 'Run approved'
    button that carries it out — the deliberate, possibly-irreversible second step."""
    safe = slack_escape((task_name or "")[:200])
    header = (f":white_check_mark: Approved {n} action(s){who} for *{safe}*. "
              f"They haven't run yet — tap *Run approved* to carry them out now.")
    fallback = f":white_check_mark: Approved {n} action(s) for {safe} — run them?"
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header}},
        {"type": "actions", "block_id": f"actions:{task_name}"[:255], "elements": [
            {"type": "button", "action_id": ACTIONS_RUN, "style": "primary",
             "text": {"type": "plain_text", "text": f"Run approved ({n})"}, "value": task_name,
             "confirm": {
                 "title": {"type": "plain_text", "text": "Run approved actions?"},
                 "text": {"type": "plain_text",
                          "text": "This performs the approved action(s) now, including any irreversible ones."},
                 "confirm": {"type": "plain_text", "text": "Run now"},
                 "deny": {"type": "plain_text", "text": "Cancel"}}},
        ]},
    ]
    return fallback, blocks


def notify_pending_actions(client: SlackClient, task, actions: list,
                           interactive: bool = False, plain_text: str = "") -> bool:
    """Tell the owner a write task planned actions awaiting approval. Interactive
    (Socket Mode configured) → Approve/Decline buttons; otherwise the plain text
    (which points to the dashboard)."""
    if interactive and actions:
        text, blocks = build_action_blocks(task.name, actions)
        return client.post(text, blocks)
    return client.post(plain_text or f"{len(actions)} action(s) await approval for '{task.name}'.")


def notify_run(client: SlackClient, task_name: str, site: str, run: Run) -> bool:
    """Send a Slack STATUS warning for a run, if one is warranted. Actual change
    notifications go through `notify.notify_result` (the agent's `changes`); this
    handles only the exceptional states."""
    # task_name/site are user-set; run.error/summary can carry agent/page content —
    # escape everything interpolated so an alert can't inject a Slack mention/link.
    name = slack_escape(task_name)
    where = slack_escape(site or "the site")
    if run.status == RunStatus.NEEDS_LOGIN:
        return client.post(
            f":lock: *{name}* needs a re-login on *{where}*. "
            f"Open the noVNC view and sign in, then it'll resume."
        )
    if run.status == RunStatus.COULD_NOT_CHECK:
        detail = slack_escape(run.error or run.summary or "the page did not load")
        return client.post(
            (f":warning: *{name}* couldn't check *{where}* this run: {detail}. "
             f"Nothing changed on my end — I'll try again next scheduled run.")[:500]
        )
    if run.status in (RunStatus.ERROR, RunStatus.BLOCKED):
        detail = slack_escape(run.error or run.summary)
        return client.post(
            (f":warning: *{name}* run {run.run_id} ended: *{run.status.value}*. {detail}")[:500]
        )
    # ok / no_change: stay quiet by design (changes go via notify_result).
    return False

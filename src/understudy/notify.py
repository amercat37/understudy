"""Understudy — notification fan-out (Slack + email-to-self).

Turns a run's outcome — the ledger delta (new / changed / gone) plus any
documents the agent produced — into a human message and sends it to whichever
channels are on. Both channels are "notify me" only: Slack posts to your channel,
email goes to your one configured address. Neither contacts the outside world.
"""
from __future__ import annotations

import html as _html
import re

from .config import Settings
from .logging_setup import get_logger

log = get_logger("notify")


def _safe_filename(name: str) -> str:
    """A mail-safe attachment filename. The name is agent-controlled, so: collapse
    control chars (a newline makes EmailMessage raise and silently drop the email),
    drop path separators / leading dots so the attachment can't carry a traversal-
    looking name (e.g. '../x') into the recipient's inbox, and clamp the length."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", name or "")
    cleaned = cleaned.replace("/", "_").replace("\\", "_").lstrip(". ").strip()
    return cleaned[:200] or "deliverable"


# Slack rejects a section over 3000 chars and a message over 50 blocks; the agent
# controls the change lines, so bound both when we build the notification body.
_MAX_CHANGE_LINES = 40
_MAX_LINE_CHARS = 500

# A small, tasteful palette. The left-border accent lets you scan a change list at a
# glance: additions read green, removals red, edits amber, everything else slate.
_ACCENTS = {"new": "#2e7d32", "gone": "#b23b3b", "changed": "#c07a00", "default": "#5b6b7b"}


def _accent_for(line: str) -> str:
    """Pick a card accent from the agent's change verb (New/Gone/Changed …)."""
    head = line.lstrip().lower()
    if head.startswith(("new", "added", "back in stock", "restock", "available")):
        return _ACCENTS["new"]
    if head.startswith(("gone", "removed", "sold", "out of stock", "delisted", "expired")):
        return _ACCENTS["gone"]
    if head.startswith(("changed", "updated", "price", "moved", "edited", "now")):
        return _ACCENTS["changed"]
    return _ACCENTS["default"]


def _bounded_changes(changes: list) -> "tuple[list[str], int]":
    """Coerce the agent-controlled change lines to safe, bounded strings + overflow
    count. Shared by every renderer so plain/HTML/Slack stay identical and no single
    line can blow Slack's per-section cap. Non-strings are coerced; blanks dropped."""
    src = changes or []
    out = []
    for c in src[:_MAX_CHANGE_LINES]:
        line = str(c).strip().replace("\n", " ")[:_MAX_LINE_CHARS]
        if line:
            out.append(line)
    return out, max(0, len(src) - _MAX_CHANGE_LINES)


def _email_shell(title: str, lead: str, *, badge: str = "", cards: "list | None" = None,
                 note: str = "", footer: str = "") -> str:
    """A branded, email-client-safe HTML notification (inline styles only, no external
    assets). EVERY interpolated value is HTML-escaped — the title/summary/change lines
    can carry untrusted page content, so this closes HTML injection into the inbox."""
    e = _html.escape
    body = ['<div style="margin:0;padding:24px 14px;background:#eef1f5;'
            "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif\">",
            '<div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:12px;'
            'padding:26px 26px 20px;box-shadow:0 1px 3px rgba(20,30,45,.10)">']
    if badge:
        body.append(f'<div style="font-size:12px;font-weight:600;color:#5b6b7b;'
                    f'letter-spacing:.03em;margin:0 0 10px">{e(badge)}</div>')
    body.append(f'<h1 style="font-size:19px;line-height:1.3;margin:0 0 6px;color:#14181f">{e(title)}</h1>')
    if lead:
        body.append(f'<p style="font-size:15px;line-height:1.5;margin:0 0 18px;color:#3a444f">{e(lead)}</p>')
    for c in (cards or []):
        body.append(f'<div style="border-left:3px solid {c["accent"]};background:#f6f8fa;'
                    f'border-radius:0 6px 6px 0;padding:9px 13px;margin:0 0 8px;'
                    f'font-size:14px;line-height:1.45;color:#26303a">{e(c["text"])}</div>')
    if note:
        body.append(f'<p style="font-size:13px;color:#5b6b7b;margin:16px 0 0">{e(note)}</p>')
    body.append(f'<div style="margin:22px 0 0;padding-top:13px;border-top:1px solid #e6e9ed;'
                f'font-size:12px;color:#9aa4af">{e(footer or "Understudy")}</div>')
    body.append("</div></div>")
    return "<!doctype html><html><body style=\"margin:0\">" + "".join(body) + "</body></html>"


def system_email(title: str, lead: str, *, badge: str = "", bullets: "list | None" = None,
                 note: str = "", footer: str = "") -> str:
    """Public helper: render any Understudy-authored notification as branded HTML with a
    neutral bulleted list (status/pending notices). Change notifications use their own
    accent-coded renderer below."""
    cards = [{"text": b, "accent": _ACCENTS["default"]} for b in (bullets or [])]
    return _email_shell(title, lead, badge=badge, cards=cards, note=note, footer=footer)


def _change_head(task_name: str, summary: str, n: int) -> str:
    return summary.strip() if summary and summary.strip() else (f"{n} change(s)" if n else "update")


def format_changes(task_name: str, summary: str, changes: list) -> "tuple[str, str]":
    """(subject, PLAIN body) from the agent's own change lines — the email fallback part
    and the base for the other renderers. Plain text: no markdown asterisks (they'd show
    literally in a mail client), just a heading and •-bulleted lines. Bounded."""
    n = len(changes or [])
    subject = f"[Understudy] {task_name}: {n} change(s)" if n else f"[Understudy] {task_name}"
    head = _change_head(task_name, summary, n)
    lines_out, overflow = _bounded_changes(changes)
    lines = [f"{task_name} — {head}"]
    lines += [f"• {ln}" for ln in lines_out]
    if overflow:
        lines.append(f"…and {overflow} more — see the dashboard.")
    return subject, "\n".join(lines)


def _deliverable_names(deliverables: list) -> str:
    return ", ".join(_safe_filename(d.name) for d in (deliverables or []))


def change_html(task_name: str, summary: str, changes: list, deliverables: list) -> str:
    """The rich HTML email for a change/deliverable run — accent-coded change cards."""
    n = len(changes or [])
    head = _change_head(task_name, summary, n)
    lines_out, overflow = _bounded_changes(changes)
    cards = [{"text": ln, "accent": _accent_for(ln)} for ln in lines_out]
    if overflow:
        cards.append({"text": f"…and {overflow} more — see the dashboard.", "accent": _ACCENTS["default"]})
    note = f"📎 Attached: {_deliverable_names(deliverables)}" if deliverables else ""
    badge = f"🔔 {n} update(s)" if n else "📄 New document(s)"
    return _email_shell(task_name, head, badge=badge, cards=cards, note=note)


def _chunk_lines(lines: list, limit: int) -> "list[str]":
    """Pack lines into newline-joined blocks each ≤ limit chars (Slack section cap)."""
    out, buf, size = [], [], 0
    for ln in lines:
        add = len(ln) + 1
        if buf and size + add > limit:
            out.append("\n".join(buf))
            buf, size = [], 0
        buf.append(ln)
        size += add
    if buf:
        out.append("\n".join(buf))
    return out


def change_blocks(task_name: str, summary: str, changes: list,
                  deliverables: list) -> "tuple[str, list]":
    """(fallback_text, Block Kit blocks) for a Slack change notification — a header line
    with an emoji + task, then accent-free bulleted sections chunked under Slack's
    3000-char/section and 50-block caps. Untrusted content is Slack-escaped. The fallback
    text carries the same escaped content (notification preview + old clients)."""
    from .slack import slack_escape
    n = len(changes or [])
    head = _change_head(task_name, summary, n)
    lines_out, overflow = _bounded_changes(changes)
    name_e = slack_escape((task_name or "")[:200])
    header = f":mag: *{name_e}*  ·  {slack_escape(head)}"[:2900]
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": header}}]
    bullets = [f"• {slack_escape(ln)}" for ln in lines_out]
    if overflow:
        bullets.append(f"…and {overflow} more — see the dashboard.")
    for chunk in _chunk_lines(bullets, 2800):
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": chunk}})
    if deliverables:
        names = slack_escape(_deliverable_names(deliverables))
        blocks.append({"type": "context",
                       "elements": [{"type": "mrkdwn", "text": f"📎 {names}"[:2900]}]})
    blocks = blocks[:48]  # header + bullets + context, well under Slack's 50
    fallback = "\n".join([f"{name_e} — {slack_escape(head)}"] + bullets)
    return fallback, blocks


# A run can deliver at most this many private emails — a backstop so a prompt
# injection or a runaway loop can't spam even your own inbox.
PRIVATE_EMAIL_PER_RUN_CAP = 10


def send_private_emails(settings: Settings, task, emails, send_fn=None) -> int:
    """Deliver PREPARED private emails to the OWNER (the 'Send Private Emails'
    connector). `emails` items are {subject, body, attachments} where each attachment
    is already a rendered ``(filename, bytes|str, mimetype)`` tuple (the runner renders
    + archives them). The recipient is LOCKED to the owner's own address via
    `resolve.email_recipient`, tagged with the task's own `private_email_tag` (set by
    the owner, never the agent) — so it can't reach a third party. Capped per run.
    Returns how many were sent."""
    import dataclasses

    from . import resolve
    from .email_notify import make_email

    base = make_email(settings)
    if not base.configured():
        log.warning("private email requested for task=%s but email isn't configured", task.name)
        return 0
    # One recipient for the whole run — the owner's address, +tag only if the owner set
    # one on the task. The agent has no say in where a delivery lands.
    to = resolve.email_recipient(settings, getattr(task, "private_email_tag", ""))
    sent = 0
    for e in (emails or [])[:PRIVATE_EMAIL_PER_RUN_CAP]:
        if not isinstance(e, dict):
            continue
        subject = (str(e.get("subject", "")).strip() or f"[Understudy] {task.name}")[:300]
        body = str(e.get("body", ""))
        attachments = e.get("attachments") or []       # already (filename, data, mimetype)
        try:
            if send_fn is not None:                       # injected for tests
                delivered = send_fn(to, subject, body, attachments)
            else:
                # the connector has its own switch — force enabled (configured() checked above)
                client = dataclasses.replace(base, enabled=True, to_addr=to)
                delivered = client.send(subject, body, attachments=attachments)
            if delivered:
                sent += 1
        except Exception:
            log.exception("private email send failed for task=%s", task.name)
    if sent:
        log.info("task=%s delivered %d private email(s) to the owner", task.name, sent)
    return sent


def _deliverable_attachment(d) -> "tuple[str, object, str]":
    """(filename, data, mimetype) for emailing a deliverable — bytes for a binary
    (xlsx/pdf/docx), text otherwise."""
    if getattr(d, "blob", ""):
        import base64
        return (_safe_filename(d.name), base64.b64decode(d.blob), d.content_type or "application/octet-stream")
    return (_safe_filename(d.name), d.content, "text/plain")


def status_message(task, run, sites: str = "") -> "tuple[str, str, str] | None":
    """(subject, plain_body, html_body) for a run in a WARNING state (needs_login /
    could_not_check / error / blocked), or None for a normal run. Slack builds its own
    emoji version in `slack.notify_run`; this is the email so an email-only user still
    hears 'couldn't check' / 'needs re-login'. ``sites`` names the specific domain(s)
    that lapsed (per-domain login report), falling back to the task's single label."""
    from .models import RunStatus
    name = task.name
    site = sites or "the site"
    if run.status == RunStatus.NEEDS_LOGIN:
        subject = f"[Understudy] {name}: needs re-login on {site}"
        lead = (f"{name} needs a re-login on {site}. Open the noVNC view and sign in, "
                f"then it will resume.")
        badge = "🔒 Needs re-login"
    elif run.status == RunStatus.COULD_NOT_CHECK:
        subject = f"[Understudy] {name}: couldn't check {site}"
        why = run.error or run.summary or "the page did not load"
        lead = (f"{name} couldn't check {site} this run: {why}. "
                f"Nothing changed on my end — it will retry next scheduled run.")
        badge = "⚠️ Couldn't check"
    elif run.status in (RunStatus.ERROR, RunStatus.BLOCKED):
        subject = f"[Understudy] {name}: run ended {run.status.value}"
        lead = (f"{name} run {run.run_id} ended: {run.status.value}. "
                f"{run.error or run.summary}")[:1000]
        badge = "⚠️ Run problem"
    else:
        return None
    html = _email_shell(name, lead, badge=badge, footer=f"Understudy · run {run.run_id}")
    return subject, lead, html


def notify_result(settings: Settings, task, run, changes, deliverables, slack, email) -> None:
    """Send the agent's change lines + any deliverables to Slack and email, if
    there's anything to say. `changes` is a list[str] of the agent's judgment."""
    changes = changes or []
    if not changes and not deliverables:
        return

    if changes:
        summary = getattr(run, "summary", "") or ""
        subject, plain = format_changes(task.name, summary, changes)
    else:
        summary = f"Produced {len(deliverables)} document(s)."
        subject = f"[Understudy] {task.name}: {len(deliverables)} document(s)"
        plain = f"{task.name} — {summary}"
    if deliverables:
        plain += "\n\n📎 Attached: " + _deliverable_names(deliverables)

    # Each channel renders from the same bounded inputs in its own idiom: Slack gets
    # Block Kit (escaped), email gets rich HTML + the plain body as the fallback part.
    html = change_html(task.name, summary, changes, deliverables)
    fallback, blocks = change_blocks(task.name, summary, changes, deliverables)
    attachments = [_deliverable_attachment(d) for d in deliverables]

    try:
        if slack is not None:
            slack.post(fallback, blocks)
    except Exception:
        log.exception("slack notify failed for run=%s", run.run_id)
    try:
        if email is not None:
            email.send(subject, plain, attachments=attachments, html=html)
    except Exception:
        log.exception("email notify failed for run=%s", run.run_id)

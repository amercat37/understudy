"""Understudy — email-to-self (a notification channel, not an action).

This is the second notify channel alongside Slack, and it stays inside the
read-only model for the same reason Slack does: it only ever sends to **your own
verified address** (the configured `to`), so it notifies you — it never contacts
a third party. It is deliberately *not* a general "send email" tool the agent can
aim anywhere; the destination is fixed by config, and the agent never invokes it.

Transport is Gmail SMTP (STARTTLS) with an app password kept in the vault. It can
carry a run's deltas as the body and attach any documents the agent produced
(e.g. a tailored resume). The SMTP send is injected so tests never open a socket.
"""
from __future__ import annotations

import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Callable

from .config import Settings
from .logging_setup import get_logger

log = get_logger("email")

# send_fn(host, port, user, password, message) -> None (raises on failure)
SendFn = Callable[[str, int, str, str, EmailMessage], None]


def _default_send(host: str, port: int, user: str, password: str, msg: EmailMessage) -> None:
    with smtplib.SMTP(host, port, timeout=30) as s:
        s.starttls()
        if user and password:
            s.login(user, password)
        s.send_message(msg)


@dataclass
class EmailClient:
    enabled: bool
    to_addr: str
    from_addr: str
    host: str
    port: int
    user: str
    password: str
    send_fn: "SendFn | None" = None  # None => module _default_send (resolved at call time)

    def configured(self) -> bool:
        return bool(self.to_addr and self.host and self.user and self.password)

    def send(self, subject: str, body: str, attachments: "list | None" = None,
             to: "str | None" = None, html: "str | None" = None) -> bool:
        """Send email. Default recipient is the ONE configured owner address (run
        notifications + the send-to-self connector — never a third party). `to` overrides
        it ONLY for the `email_send` capability, whose caller must have already checked the
        recipient against the owner's allowlist. Each attachment is a tuple
        ``(filename, data)`` or ``(filename, data, mimetype)``; `data` is str or bytes.

        `html`, when given, is sent as a ``text/html`` alternative — the mail client
        shows it and falls back to the plain `body`. Understudy-authored notifications
        pass rich HTML here; agent-authored/third-party sends leave it None (plain only,
        so no page-supplied markup is ever rendered)."""
        recipient = (to or self.to_addr or "").strip()
        if not self.enabled:
            log.info("email disabled; skipping send")
            return False
        if not self.configured():
            log.warning("email not fully configured (to/host/user/app-password); skipping")
            return False
        if not recipient:
            log.warning("email send with no recipient; skipping")
            return False
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.from_addr or self.user
        msg["To"] = recipient
        msg.set_content(body)
        if html:
            # multipart/alternative: plain first (fallback), HTML preferred by clients.
            msg.add_alternative(html, subtype="html")
        for att in (attachments or []):
            filename = att[0]
            data = att[1]
            mimetype = att[2] if len(att) > 2 else "text/plain"
            if isinstance(data, str):
                data = data.encode("utf-8")
            maintype, _, subtype = mimetype.partition("/")
            subtype = (subtype or "octet-stream").split(";")[0].strip()
            msg.add_attachment(data, maintype=maintype or "application",
                               subtype=subtype, filename=filename)
        send = self.send_fn or _default_send  # module-level default, monkeypatchable
        try:
            send(self.host, self.port, self.user, self.password, msg)
        except Exception as exc:
            log.error("email send failed: %s", exc)
            return False
        log.info("emailed %r to %s (%d attachment(s))", subject, recipient, len(attachments or []))
        return True


def make_email(settings: Settings) -> EmailClient:
    """Build an EmailClient from the effective config (DB over env) + vault password."""
    from . import resolve
    c = resolve.email_config(settings)
    return EmailClient(
        enabled=c["enabled"], to_addr=c["to"], from_addr=c["from_addr"],
        host=c["host"], port=c["port"], user=c["user"], password=c["password"],
    )

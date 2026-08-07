"""Tests for the email-to-self channel (SMTP injected; no socket)."""
from __future__ import annotations

import dataclasses

from understudy.email_notify import EmailClient, make_email


def _client(**over):
    sent = []

    def send_fn(host, port, user, password, msg):
        sent.append((host, port, user, password, msg))

    base = dict(enabled=True, to_addr="me@example.com", from_addr="me@example.com",
                host="smtp.gmail.com", port=587, user="me@example.com", password="app-pw",
                send_fn=send_fn)
    base.update(over)
    return EmailClient(**base), sent


def test_send_happy_path():
    c, sent = _client()
    ok = c.send("Subject here", "Body here")
    assert ok is True and len(sent) == 1
    msg = sent[0][4]
    assert msg["To"] == "me@example.com" and msg["Subject"] == "Subject here"


def test_send_locked_to_configured_address():
    c, sent = _client()
    c.send("s", "b")
    # the recipient is always the configured to-address, never anything else
    assert sent[0][4]["To"] == "me@example.com"


def test_disabled_does_not_send():
    c, sent = _client(enabled=False)
    assert c.send("s", "b") is False and sent == []


def test_unconfigured_does_not_send():
    c, sent = _client(password="")   # no app password
    assert c.send("s", "b") is False and sent == []


def test_attachments_included():
    c, sent = _client()
    c.send("s", "b", attachments=[("resume.md", "# Resume\ncontent")])
    msg = sent[0][4]
    atts = [p for p in msg.iter_attachments()]
    assert len(atts) == 1
    assert atts[0].get_filename() == "resume.md"


def test_send_plain_only_is_not_multipart():
    """No html => byte-for-byte the historical single-part text/plain email."""
    c, sent = _client()
    c.send("s", "plain body")
    msg = sent[0][4]
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content().strip() == "plain body"


def test_send_html_makes_multipart_alternative():
    """With html, the message carries BOTH parts: plain fallback + text/html."""
    c, sent = _client()
    c.send("s", "plain fallback", html="<!doctype html><html><body><b>hi</b></body></html>")
    msg = sent[0][4]
    assert msg.get_content_type() == "multipart/alternative"
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    html = msg.get_body(preferencelist=("html",)).get_content()
    assert "plain fallback" in plain and "<b>hi</b>" in html


def test_send_html_with_attachments_is_mixed_and_keeps_both_parts():
    c, sent = _client()
    c.send("s", "plain", html="<html><body>rich</body></html>",
           attachments=[("r.md", "# Resume")])
    msg = sent[0][4]
    assert msg.get_content_type() == "multipart/mixed"
    assert msg.get_body(preferencelist=("html",)).get_content().strip().endswith("</body></html>")
    atts = list(msg.iter_attachments())
    assert len(atts) == 1 and atts[0].get_filename() == "r.md"


def test_send_failure_returns_false():
    def boom(*a):
        raise OSError("smtp down")
    c = EmailClient(enabled=True, to_addr="me@x.com", from_addr="me@x.com",
                    host="h", port=587, user="u", password="p", send_fn=boom)
    assert c.send("s", "b") is False


def test_make_email_disabled_by_default(settings):
    # nothing configured/enabled in the test settings -> a safe, disabled client
    c = make_email(settings)
    assert c.enabled is False
    assert c.send("s", "b") is False

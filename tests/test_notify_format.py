"""Rendering tests for the notification formats — plain email fallback, rich HTML,
and Slack Block Kit. The through-line: the SAME bounded inputs render in each channel's
idiom, untrusted content can never inject markup, and Slack's caps are respected."""
from __future__ import annotations

from understudy import notify
from understudy.models import Run, RunStatus


class _Task:
    def __init__(self, name):
        self.name = name


# --- plain email fallback --------------------------------------------------------

def test_plain_body_has_no_markdown_asterisks():
    """The plain part is what a mail client shows if HTML is stripped — it must not
    carry Slack's *bold* syntax (which would render as literal asterisks)."""
    _, body = notify.format_changes("Anker price", "1 change", ["Changed: $99 -> $89"])
    assert "*" not in body
    assert body.startswith("Anker price — 1 change")
    assert "• Changed: $99 -> $89" in body


def test_plain_body_bounds_lines_and_summarizes_overflow():
    _, body = notify.format_changes("t", "s", [f"New: item {i}" for i in range(200)])
    lines = body.split("\n")
    assert len(lines) <= 45
    assert any("more" in ln for ln in lines)
    assert all(len(ln) <= 3000 for ln in lines)


# --- rich HTML email -------------------------------------------------------------

def test_change_html_is_a_document_with_accent_cards():
    html = notify.change_html("Anker price", "1 change",
                              ["New: Anker Prime", "Gone: PowerCore", "Changed: 737 now $89"], [])
    assert html.lower().startswith("<!doctype html>")
    assert "Anker price" in html and "1 change" in html
    # accent colors: New=green, Gone=red, Changed=amber
    assert notify._ACCENTS["new"] in html
    assert notify._ACCENTS["gone"] in html
    assert notify._ACCENTS["changed"] in html


def test_change_html_escapes_untrusted_content_no_injection():
    """A change line / task name carrying HTML must be escaped — never rendered as
    live markup in the inbox."""
    html = notify.change_html("<script>evil</script>", "sum",
                              ["New: <img src=x onerror=alert(1)>"], [])
    assert "<script>evil" not in html
    assert "&lt;script&gt;" in html
    assert "<img src=x" not in html
    assert "&lt;img" in html


def test_change_html_notes_attachments():
    class D:
        name = "report.docx"
    html = notify.change_html("Digest", "produced", [], [D()])
    assert "📎 Attached: report.docx" in html
    assert "New document" in html   # badge for a deliverable-only run


# --- Slack Block Kit -------------------------------------------------------------

def test_change_blocks_header_and_escaped_bullets():
    fallback, blocks = notify.change_blocks("Anker", "1 change", ["New: <!channel> BUY"], [])
    assert blocks[0]["type"] == "section"
    assert ":mag:" in blocks[0]["text"]["text"] and "*Anker*" in blocks[0]["text"]["text"]
    joined = " ".join(b["text"]["text"] for b in blocks if b.get("type") == "section")
    assert "<!channel>" not in joined and "&lt;!channel&gt;" in joined
    # fallback text carries the escaped content too (notification preview / old clients)
    assert "<!channel>" not in fallback and "&lt;!channel&gt;" in fallback


def test_change_blocks_respect_slack_caps():
    """Every section stays under Slack's 3000-char cap and the message under 50 blocks,
    even with many long change lines."""
    changes = ["Changed: " + "X" * 480 for _ in range(40)]
    _, blocks = notify.change_blocks("t", "s", changes, [])
    assert len(blocks) <= 50
    for b in blocks:
        if b.get("type") == "section":
            assert len(b["text"]["text"]) <= 3000


def test_change_blocks_attachment_context():
    class D:
        name = "a.xlsx"
    _, blocks = notify.change_blocks("t", "s", ["New: x"], [D()])
    ctx = [b for b in blocks if b.get("type") == "context"]
    assert ctx and "📎" in ctx[0]["elements"][0]["text"] and "a.xlsx" in ctx[0]["elements"][0]["text"]


# --- status warnings (email) -----------------------------------------------------

def test_status_message_returns_plain_and_html():
    run = Run(task_id=1, run_id="r9", status=RunStatus.COULD_NOT_CHECK, summary="site 503")
    subject, plain, html = notify.status_message(_Task("Anker"), run, sites="ebay.com")
    assert "couldn't check" in subject and "couldn't check" in plain
    assert "*" not in plain
    assert html.lower().startswith("<!doctype html>")
    # badge + footer present (the apostrophe in "Couldn't" is correctly HTML-escaped)
    assert "check" in html and "run r9" in html


def test_status_message_none_for_ok_run():
    run = Run(task_id=1, run_id="r", status=RunStatus.OK)
    assert notify.status_message(_Task("t"), run) is None


def test_system_email_escapes_bullets():
    html = notify.system_email("Task", "lead text", badge="✋ Approval needed",
                               bullets=["Buy <b>widget</b> [web_write] — IRREVERSIBLE"])
    assert "Approval needed" in html and "lead text" in html
    assert "<b>widget</b>" not in html and "&lt;b&gt;widget" in html

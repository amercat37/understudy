"""Tests for in-place document delivery: LibreOffice docx→PDF render + page count, and the
produced-file email-attachment path (attach a sandbox-written file verbatim, optionally
converting to PDF) that preserves a resume's real Word formatting instead of rebuilding it
from markdown. The markdown path stays backward-compatible."""
from __future__ import annotations

import io

import docx

from understudy import render, runner
from understudy.models import Run, RunStatus


def _docx_bytes(nparas: int = 5) -> bytes:
    d = docx.Document()
    d.add_heading("Resume", 0)
    for i in range(nparas):
        d.add_paragraph("Accomplishment line %d with some detail." % i)
    b = io.BytesIO()
    d.save(b)
    return b.getvalue()


# --------------------------------------------------------- render helpers (LibreOffice)
def test_docx_to_pdf_produces_a_pdf():
    pdf = render.docx_to_pdf(_docx_bytes(3))
    assert pdf[:5] == b"%PDF-"
    assert render.pdf_page_count(pdf) >= 1


def test_pdf_page_count_detects_multiple_pages():
    pdf = render.docx_to_pdf(_docx_bytes(120))   # long enough to spill past one page
    assert render.pdf_page_count(pdf) >= 2


def test_pdf_page_count_on_bad_bytes_is_zero():
    assert render.pdf_page_count(b"not a pdf") == 0


# ------------------------------------------------- produced-file email attachments
def _run(task) -> Run:
    return Run(task_id=task.id, run_id="deliv01", status=RunStatus.OK)


def test_produced_file_attached_verbatim(settings, synced_task):
    """A {"file": …} attachment sends the sandbox's exact bytes — no re-rendering — so an
    in-place-edited .docx keeps its formatting byte-for-byte."""
    raw = _docx_bytes(4)
    emails = [{"subject": "s", "body": "b",
               "attachments": [{"name": "Resume - Acme.docx", "file": "resume.docx"}]}]
    prepared = runner._prepare_private_emails(
        settings, synced_task, _run(synced_task), emails,
        produced_files=[{"name": "resume.docx", "data": raw, "is_binary": True}])
    fn, data, mime = prepared[0]["attachments"][0]
    assert fn == "Resume - Acme.docx"
    assert data == raw                              # exact bytes preserved
    assert "wordprocessingml" in mime


def test_produced_file_converted_to_pdf(settings, synced_task):
    raw = _docx_bytes(4)
    emails = [{"subject": "s", "body": "b",
               "attachments": [{"name": "Resume - Acme.pdf", "file": "resume.docx", "convert": "pdf"}]}]
    prepared = runner._prepare_private_emails(
        settings, synced_task, _run(synced_task), emails,
        produced_files=[{"name": "resume.docx", "data": raw, "is_binary": True}])
    fn, data, mime = prepared[0]["attachments"][0]
    assert fn.endswith(".pdf") and mime == "application/pdf"
    assert data[:5] == b"%PDF-"


def test_markdown_attachment_still_renders(settings, synced_task):
    """Backward-compat: the text-native (markdown) path is unchanged when there are no
    produced files."""
    emails = [{"subject": "s", "body": "b",
               "attachments": [{"name": "r.docx", "format": "docx", "markdown": "# Name\n- bullet"}]}]
    prepared = runner._prepare_private_emails(settings, synced_task, _run(synced_task), emails)
    fn, data, mime = prepared[0]["attachments"][0]
    assert fn.endswith(".docx") and "wordprocessingml" in mime and len(data) > 0


def test_parse_result_preserves_file_and_convert(settings, synced_task):
    """Regression: parse_result sanitizes email attachments to a key whitelist — it MUST
    keep 'file'/'convert' or the produced-file delivery silently degrades to an empty doc."""
    import json
    from understudy import agent
    payload = {"outcome": "changes", "summary": "s", "changes": [],
               "emails": [{"subject": "x", "body": "y", "attachments": [
                   {"name": "Resume.docx", "file": "resume.docx"},
                   {"name": "Resume.pdf", "file": "resume.docx", "convert": "pdf"}]}]}
    stdout = json.dumps({"result": json.dumps(payload), "total_cost_usd": 0.0})
    res = agent.parse_result(0, stdout, "")
    atts = res.emails[0]["attachments"]
    assert atts[0]["file"] == "resume.docx"
    assert atts[1]["file"] == "resume.docx" and atts[1]["convert"] == "pdf"


def test_missing_produced_file_falls_back_to_render(settings, synced_task):
    """A {"file": …} that wasn't produced falls through to the text-native renderer rather
    than crashing (here the same dict also carries 'content', so it renders as text)."""
    emails = [{"subject": "s", "body": "b",
               "attachments": [{"name": "x.txt", "file": "nope.docx", "content": "hello"}]}]
    prepared = runner._prepare_private_emails(
        settings, synced_task, _run(synced_task), emails, produced_files=[])
    fn, data, mime = prepared[0]["attachments"][0]
    assert data  # rendered a fallback, did not raise

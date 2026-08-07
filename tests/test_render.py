"""Rendering agent-declared attachments into real Office files (xlsx/pdf/docx)."""
from __future__ import annotations

import io

from understudy import render


def test_render_xlsx_from_rows():
    fn, data, mime = render.render_attachment(
        {"name": "jobs.xlsx", "format": "xlsx", "rows": [["Company", "Role"], ["Acme", "SDE"]]})
    assert fn == "jobs.xlsx" and "spreadsheetml" in mime
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data))
    assert wb.active["A2"].value == "Acme"


def test_render_xlsx_from_csv_content():
    fn, data, mime = render.render_attachment(
        {"name": "x.xlsx", "format": "xlsx", "content": "a,b\n1,2"})
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data))
    assert wb.active["A1"].value == "a" and str(wb.active["B2"].value) == "2"


def test_render_pdf_from_markdown():
    fn, data, mime = render.render_attachment(
        {"name": "resume.pdf", "format": "pdf", "markdown": "# Sam Rivera\n\n- Python\n- K8s"})
    assert fn == "resume.pdf" and mime == "application/pdf"
    assert data[:5] == b"%PDF-"


def test_render_docx_from_markdown():
    fn, data, mime = render.render_attachment(
        {"name": "cover.docx", "format": "docx", "markdown": "# Cover Letter\n\nDear team,"})
    assert fn == "cover.docx" and "wordprocessingml" in mime
    import docx
    doc = docx.Document(io.BytesIO(data))
    assert any("Cover Letter" in p.text for p in doc.paragraphs)


def test_render_pptx_from_slides():
    fn, data, mime = render.render_attachment(
        {"name": "deck.pptx", "format": "pptx",
         "slides": [{"title": "Overview", "bullets": ["A", "B"]}, {"title": "Details", "body": "x"}]})
    assert fn == "deck.pptx" and "presentationml" in mime
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))
    assert [s.shapes.title.text for s in prs.slides] == ["Overview", "Details"]


def test_format_inferred_from_extension():
    _, data, mime = render.render_attachment({"name": "sheet.xlsx", "rows": [["x"]]})
    assert "spreadsheetml" in mime


def test_text_is_default_and_malformed_falls_back():
    fn, data, mime = render.render_attachment({"name": "notes.txt", "content": "hello"})
    assert data == b"hello" and mime.startswith("text/")
    # a broken spec (xlsx with non-list rows and no content) must not raise
    fn, data, mime = render.render_attachment({"name": "b.xlsx", "format": "xlsx", "rows": "notalist"})
    import openpyxl  # still produces a (empty) valid workbook
    openpyxl.load_workbook(io.BytesIO(data))
    # name with no usable spec -> text fallback, never raises
    assert render.render_attachment({"name": "x"})[2].startswith("text/")

"""Text extraction from uploaded binary assets (docx / xlsx / txt), graceful fallback."""
from __future__ import annotations

import io

from understudy import extract


def _docx(text):
    import docx
    d = docx.Document()
    d.add_paragraph(text)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _xlsx(rows):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_extract_docx():
    assert "HELLO-DOCX" in extract.extract_text("r.docx", _docx("HELLO-DOCX resume body"))


def test_extract_xlsx():
    out = extract.extract_text("j.xlsx", _xlsx([["Company", "Role"], ["Acme", "HELLO-XLSX"]]))
    assert "HELLO-XLSX" in out and "Company" in out


def test_extract_text_files():
    assert extract.extract_text("n.txt", b"HELLO-TXT") == "HELLO-TXT"
    assert extract.extract_text("d.csv", b"a,b\n1,2") == "a,b\n1,2"


def test_extract_garbage_is_graceful():
    # a mislabeled / corrupt binary must return '' rather than raise
    assert extract.extract_text("x.pdf", b"not a real pdf") == ""
    assert extract.extract_text("x.docx", b"\x00\x01\x02 not a zip") == ""


def test_is_text_file():
    assert extract.is_text_file("a.txt") and extract.is_text_file("a.md")
    assert not extract.is_text_file("a.docx") and not extract.is_text_file("a.pdf")


def test_guess_content_type():
    assert "wordprocessing" in extract.guess_content_type("r.docx")
    assert extract.guess_content_type("r.pdf") == "application/pdf"

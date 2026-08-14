"""Understudy — render an agent-declared attachment into a real file.

The agent is text-only, so it can't hand-author a binary Office file. Instead it
emits *text-native* content plus a format, and we produce the bytes here:

  {"name": "jobs.xlsx",   "format": "xlsx", "rows": [["Company","Role"], …]}
  {"name": "resume.pdf",  "format": "pdf",  "markdown": "# Sam Rivera …"}
  {"name": "notes.txt",   "content": "plain text"}          # default: text

`render_attachment` returns ``(filename, bytes, mimetype)`` and NEVER raises — an
unknown/failed format falls back to a UTF-8 text file so a bad spec can't break a
run's delivery.
"""
from __future__ import annotations

import csv as _csv
import io

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _with_ext(name: str, ext: str) -> str:
    if _ext(name) == ext:
        return name
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return f"{stem or 'file'}.{ext}"


def render_attachment(att: dict) -> "tuple[str, bytes, str]":
    name = (str(att.get("name") or "").strip()) or "attachment"
    fmt = str(att.get("format") or _ext(name)).lower()
    try:
        if fmt in ("xlsx", "excel", "spreadsheet"):
            rows = att.get("rows")
            if not isinstance(rows, list):
                rows = _csv_to_rows(str(att.get("content", "")))
            return _with_ext(name, "xlsx"), render_xlsx(rows), XLSX_MIME
        if fmt == "pdf":
            md = str(att.get("markdown") or att.get("content", ""))
            return _with_ext(name, "pdf"), render_pdf(md), "application/pdf"
        if fmt in ("docx", "word"):
            md = str(att.get("markdown") or att.get("content", ""))
            return _with_ext(name, "docx"), render_docx(md), DOCX_MIME
        if fmt in ("pptx", "powerpoint", "slides"):
            slides = att.get("slides")
            if not isinstance(slides, list):
                slides = [{"title": name, "body": str(att.get("markdown") or att.get("content", ""))}]
            return _with_ext(name, "pptx"), render_pptx(slides), PPTX_MIME
    except Exception:  # noqa: BLE001 - never break delivery on a bad spec
        pass
    return name, str(att.get("content", "")).encode("utf-8"), "text/plain; charset=utf-8"


def _csv_to_rows(text: str) -> list:
    if not text.strip():
        return []
    return [list(r) for r in _csv.reader(io.StringIO(text))]


def render_xlsx(rows: list) -> bytes:
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in (rows or []):
        if isinstance(row, (list, tuple)):
            ws.append(["" if c is None else c for c in row])
        else:
            ws.append([row])                     # a scalar row -> single cell
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def render_pdf(md_text: str) -> bytes:
    """Markdown -> HTML -> PDF (fpdf2). Plain but real; no system libraries."""
    import markdown as _md
    from fpdf import FPDF
    html = _md.markdown(md_text or "", extensions=["tables"])
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    try:
        pdf.write_html(html)
    except Exception:  # noqa: BLE001 - fall back to raw text if the HTML trips fpdf
        pdf.multi_cell(0, 6, (md_text or "").encode("latin-1", "replace").decode("latin-1"))
    out = pdf.output()
    return bytes(out)


def render_docx(md_text: str) -> bytes:
    """Markdown -> .docx (python-docx). Headings (#…) and bullets (-/*) recognized;
    everything else becomes paragraphs. Plain styling."""
    import docx
    doc = docx.Document()
    for line in (md_text or "").splitlines():
        s = line.rstrip()
        if not s:
            continue
        if s.startswith("#"):
            level = len(s) - len(s.lstrip("#"))
            doc.add_heading(s.lstrip("#").strip(), level=min(max(level, 1), 4))
        elif s.lstrip().startswith(("- ", "* ")):
            doc.add_paragraph(s.lstrip()[2:], style="List Bullet")
        else:
            doc.add_paragraph(s)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def render_pptx(slides: list) -> bytes:
    """A slide deck from [{title, bullets:[…]} | {title, body}]. Plain layout."""
    from pptx import Presentation
    prs = Presentation()
    layout = prs.slide_layouts[1]                    # Title + Content
    for sl in (slides or []):
        if not isinstance(sl, dict):
            continue
        slide = prs.slides.add_slide(layout)
        slide.shapes.title.text = str(sl.get("title", ""))
        tf = slide.placeholders[1].text_frame
        bullets = sl.get("bullets")
        if isinstance(bullets, list) and bullets:
            for i, b in enumerate(bullets):
                para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
                para.text = str(b)
        else:
            tf.text = str(sl.get("body", ""))
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


PDF_MIME = "application/pdf"


def docx_to_pdf(docx_bytes: bytes, timeout: int = 90) -> bytes:
    """Render a .docx to PDF with headless LibreOffice — offline, laid out the way Word
    lays it out (so a resume paginates faithfully). Returns PDF bytes; raises on failure.
    A private per-call UserInstallation profile avoids clashes between concurrent runs."""
    import os
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "doc.docx")
        with open(src, "wb") as f:
            f.write(docx_bytes)
        profile = "file://" + os.path.join(td, "loprofile")
        subprocess.run(
            ["soffice", "--headless", "--nologo", "--nofirststartwizard", "--norestore",
             f"-env:UserInstallation={profile}", "--convert-to", "pdf", "--outdir", td, src],
            check=True, timeout=timeout, capture_output=True)
        out = os.path.join(td, "doc.pdf")
        with open(out, "rb") as f:
            return f.read()


def pdf_page_count(pdf_bytes: bytes) -> int:
    """Number of pages in a PDF (via pypdf); 0 if it can't be read."""
    try:
        from pypdf import PdfReader
        return len(PdfReader(io.BytesIO(pdf_bytes)).pages)
    except Exception:
        return 0

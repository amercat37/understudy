"""Understudy — pull readable TEXT out of an uploaded file.

The agent is text-only (`claude -p`), so a binary asset (a `.docx` resume, a `.pdf`
spec, an `.xlsx` sheet) can't be handed to it as-is. On upload we extract its text
here and store that as the asset's `content` (what the agent sees), keeping the
original bytes separately for download. Everything degrades gracefully: an
unreadable or unknown file yields ``""`` rather than raising.
"""
from __future__ import annotations

import io
import mimetypes

_TEXT_EXTS = {"txt", "text", "md", "markdown", "csv", "tsv", "json", "log", "yaml", "yml", "html", "htm"}


def _ext(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""


def guess_content_type(filename: str) -> str:
    return mimetypes.guess_type(filename or "")[0] or "application/octet-stream"


def is_text_file(filename: str) -> bool:
    """True for files we store as plain text (no separate binary blob needed)."""
    ct = guess_content_type(filename)
    return ct.startswith("text/") or _ext(filename) in _TEXT_EXTS


def extract_text(filename: str, data: bytes) -> str:
    """Best-effort readable text from `data` (raw file bytes). ``""`` if we can't."""
    ext = _ext(filename)
    if ext in _TEXT_EXTS:
        return data.decode("utf-8", errors="replace")
    if ext == "docx":
        return _from_docx(data)
    if ext == "pdf":
        return _from_pdf(data)
    if ext in ("xlsx", "xlsm"):
        return _from_xlsx(data)
    # last resort: maybe it's really text with an odd/no extension
    try:
        text = data.decode("utf-8")
        if text.isprintable() or "\n" in text or "\t" in text:
            return text
    except (UnicodeDecodeError, AttributeError):
        pass
    return ""


def _from_docx(data: bytes) -> str:
    try:
        import docx  # python-docx
        doc = docx.Document(io.BytesIO(data))
        parts = [p.text for p in doc.paragraphs]
        for table in doc.tables:
            for row in table.rows:
                parts.append("\t".join(c.text for c in row.cells))
        return "\n".join(p for p in parts if p is not None).strip()
    except Exception:  # noqa: BLE001 - never let a bad file raise
        return ""


def _from_pdf(data: bytes) -> str:
    try:
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    except Exception:  # noqa: BLE001
        return ""


def _from_xlsx(data: bytes) -> str:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        out = []
        for ws in wb.worksheets:
            out.append(f"# sheet: {ws.title}")
            for row in ws.iter_rows(values_only=True):
                out.append("\t".join("" if c is None else str(c) for c in row))
        return "\n".join(out).strip()
    except Exception:  # noqa: BLE001
        return ""

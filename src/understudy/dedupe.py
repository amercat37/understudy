"""Understudy — deduplication.

A watcher that pings you about the same eBay listing every night is useless.
Dedupe is what makes Understudy quiet: a finding is only *new* if its stable
``key`` has never been seen, or if its content changed since last time.

* ``fingerprint(text)`` — a normalized SHA-256 of the content.
* ``classify()`` — given the store and a fresh finding, decide NEW / CHANGED /
  SAME, and update the store accordingly.

Keeping this tiny and pure makes it trivial to unit-test the "only alert on new"
guarantee, which is the whole point of the project.
"""
from __future__ import annotations

import hashlib
import re
from enum import Enum
from pathlib import Path

from . import db
from .models import Finding


class Change(str, Enum):
    NEW = "new"        # never seen this key before
    CHANGED = "changed"  # seen the key, but the content differs
    SAME = "same"      # seen the key, content identical


def fingerprint(text: str) -> str:
    """Whitespace-normalized SHA-256 so trivial reformatting isn't a 'change'."""
    normalized = re.sub(r"\s+", " ", (text or "").strip()).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def content_fingerprint(*fields: str) -> str:
    """Fingerprint of several fields with per-field whitespace normalization but
    PRESERVED boundaries. Normalizing each field before joining (rather than
    concatenating then normalizing) means content shifting across field
    boundaries between runs is still detected as a change — a plain separator
    can't fix this because 0x1c-0x1f and other separators count as `\\s`."""
    norm = [re.sub(r"\s+", " ", (f or "").strip()).lower() for f in fields]
    return hashlib.sha256("\n".join(norm).encode("utf-8")).hexdigest()


def classify(db_path: Path, finding: Finding) -> Change:
    """Compare `finding` against what's stored and persist the current state.

    Returns whether it is NEW, CHANGED, or SAME. Callers alert only on
    NEW/CHANGED. This function is the single writer of the findings table for a
    run, so the decision and the record never drift apart.
    """
    # content_fingerprint normalizes each field then joins, so a real change that
    # shifts content across the title/body/url boundary is not misreported as SAME.
    fp = finding.fingerprint or content_fingerprint(
        finding.title, finding.body, finding.url)
    finding.fingerprint = fp

    existing = db.find_finding(db_path, finding.task_id, finding.key)
    if existing is None:
        db.upsert_finding(db_path, finding)
        return Change.NEW
    if existing.fingerprint != fp:
        db.upsert_finding(db_path, finding)
        return Change.CHANGED
    return Change.SAME

"""Tests for log redaction — defense-in-depth against leaking a secret if some
future caller logs a header, token, or settings object by mistake."""
from __future__ import annotations

import logging

from understudy.logging_setup import RedactionFilter


def _msg(text):
    rec = logging.LogRecord("x", logging.INFO, "p", 1, text, None, None)
    RedactionFilter().filter(rec)
    return rec.getMessage()


def test_redacts_bearer_token():
    out = _msg("Authorization: Bearer eyJhbGci0123456789abcdefTOKENVALUE")
    assert "TOKENVALUE" not in out and "REDACTED" in out


def test_redacts_password_and_secret_kv():
    assert "hunter2secret" not in _msg("login password=hunter2secret ok")
    assert "APPPW12345" not in _msg('{"client_secret": "APPPW12345"}')


def test_redacts_underscore_compound_keys():
    # access_token / refresh_token / signing_secret must also be masked
    assert "TOKVAL123456" not in _msg("access_token=TOKVAL123456")
    assert "REFRESHVAL99" not in _msg('"refresh_token": "REFRESHVAL99"')
    assert "SIGNVAL12345" not in _msg("signing_secret=SIGNVAL12345")


def test_does_not_redact_midword_or_keys_without_values():
    # 'token_endpoint=https://…' is a URL value we WANT to keep readable-ish, but
    # more importantly a bare word like 'footokenbar' must not trigger redaction.
    assert _msg("this footokenbar is fine") == "this footokenbar is fine"


def test_redacts_known_prefixes():
    assert "REDACTED" in _msg("token is sk-ant-oat01-abcdef123456")


def test_leaves_normal_text_alone():
    out = _msg("RUN START task=ebay mode=read run=abc123")
    assert out == "RUN START task=ebay mode=read run=abc123"


def test_role_gives_each_process_its_own_log_file(tmp_path):
    import dataclasses
    from understudy.config import Settings
    from understudy.logging_setup import setup_logging
    s = dataclasses.replace(Settings(), logs_dir=tmp_path, log_level="INFO")
    setup_logging(s, role="schedule")
    logging.getLogger("t").info("hello")
    assert (tmp_path / "understudy-schedule.log").exists()
    # different role -> different file (no shared RotatingFileHandler to corrupt)
    setup_logging(s, role="serve")
    logging.getLogger("t").info("hello")
    assert (tmp_path / "understudy-serve.log").exists()


def test_formatter_redacts_secret_in_traceback():
    """A secret that lands in an exception message is scrubbed from the rendered
    traceback, not just the log message."""
    import sys
    from understudy.logging_setup import RedactingFormatter, _FORMAT, _DATEFMT
    fmt = RedactingFormatter(_FORMAT, datefmt=_DATEFMT)
    try:
        raise ValueError("token=SUPERSECRETTOKENVALUE embedded in the error")
    except ValueError:
        rec = logging.LogRecord("x", logging.ERROR, "p", 1, "boom", None, sys.exc_info())
    rec.run_id = "-"
    out = fmt.format(rec)
    assert "SUPERSECRETTOKENVALUE" not in out and "REDACTED" in out
    assert "Traceback" in out            # the traceback was rendered (and scrubbed)

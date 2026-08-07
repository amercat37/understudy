"""Understudy — logging.

Logging here is a first-class feature, not an afterthought. The whole point is
that you can copy a chunk of the log, paste it into a chat, and it contains
everything needed to diagnose a problem:

* Every line carries a timestamp, level, module, and — during a task run — the
  short ``run_id`` so you can grep one run out of an interleaved log.
* Each run is bracketed by a ``RUN START`` / ``RUN END`` banner that records the
  task, mode, duration, status, and (when available) token/cost usage.
* Secrets are redacted by construction: a filter masks anything that looks like
  a token, so you never have to think about whether a log is safe to share.

Output goes to stdout (so ``docker compose logs`` shows it) and to a rotating
file under ``logs/`` (so history survives a restart).
"""
from __future__ import annotations

import contextvars
import logging
import logging.handlers
import re
from pathlib import Path

from .config import SECRET_PREFIXES, Settings

# The run_id in scope for the current task run. Empty outside a run. Set with
# `bind_run(run_id)`; every log record picks it up automatically.
_run_id: contextvars.ContextVar[str] = contextvars.ContextVar("run_id", default="")

# Redaction patterns, applied to every log message as defense-in-depth so a
# secret never leaks even if some future caller logs a whole settings object,
# a header dict, or a token by mistake. Each is (regex, replacement).
_REDACTIONS = [
    # Known token prefixes (sk-ant-, xoxb-, ghp_, …) — keep the prefix, mask the rest.
    (re.compile(r"(" + "|".join(re.escape(p) for p in SECRET_PREFIXES) + r")[A-Za-z0-9_\-]{6,}"),
     r"\1…REDACTED"),
    # Bearer tokens (covers MCP m2m access tokens, Authorization headers).
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{10,}"), r"\1…REDACTED"),
    # key=value / key: "value" for sensitive keys. The lookbehind (not a preceding
    # alphanumeric) lets underscore-compound keys match too — access_token=,
    # refresh_token=, signing_secret= — while not firing mid-word (footokenbar).
    (re.compile(r"(?i)(?<![A-Za-z0-9])(password|secret|token|api[_-]?key)"
                r"(['\"]?\s*[:=]\s*['\"]?)([^\s'\"]{6,})"), r"\1\2…REDACTED"),
]


def bind_run(run_id: str) -> contextvars.Token:
    return _run_id.set(run_id)


def unbind_run(token: contextvars.Token) -> None:
    _run_id.reset(token)


class _RunIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = _run_id.get() or "-"
        return True


class RedactionFilter(logging.Filter):
    """Mask token-shaped substrings in every message before it is emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return True
        redacted = msg
        for pattern, repl in _REDACTIONS:
            redacted = pattern.sub(repl, redacted)
        if redacted != msg:
            record.msg = redacted
            record.args = ()
        return True


_FORMAT = "%(asctime)s %(levelname)-7s [%(run_id)s] %(name)s: %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


class RedactingFormatter(logging.Formatter):
    """Redact the *fully formatted* record — message AND any exception traceback.

    RedactionFilter only masks record.getMessage(); the traceback is rendered by
    the formatter afterward and would slip through. Scrubbing the final string
    closes that gap so a secret that ever lands in an exception's args can't reach
    a log file or stdout. Defense-in-depth over "don't put secrets in exceptions."
    """

    def format(self, record: logging.LogRecord) -> str:
        out = super().format(record)
        for pattern, repl in _REDACTIONS:
            out = pattern.sub(repl, out)
        return out


def setup_logging(settings: Settings, role: str = "") -> None:
    """Idempotently configure the root logger. Call once at startup.

    `role` names the log file per process (e.g. `understudy-schedule.log`). The
    container runs the scheduler, dashboard, and Slack listener as separate
    processes; a single `RotatingFileHandler` shared across them corrupts logs on
    rotation, so each process gets its own file. All processes still stream to
    stdout, so `docker compose logs` shows the interleaved whole."""
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(getattr(logging, settings.log_level, logging.INFO))

    # Clear our own handlers on re-init (e.g. under pytest) so we don't double-log,
    # and close them so re-initializing doesn't leak file descriptors.
    for h in list(root.handlers):
        if getattr(h, "_understudy", False):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:  # pragma: no cover - defensive
                pass

    fmt = RedactingFormatter(_FORMAT, datefmt=_DATEFMT)
    run_filter = _RunIdFilter()
    redact = RedactionFilter()

    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    stream.addFilter(run_filter)
    stream.addFilter(redact)
    stream._understudy = True  # type: ignore[attr-defined]
    root.addHandler(stream)

    safe_role = "".join(c for c in role if c.isalnum() or c in "-_")
    fname = f"understudy-{safe_role}.log" if safe_role else "understudy.log"
    file_path: Path = settings.logs_dir / fname
    fileh = logging.handlers.RotatingFileHandler(
        file_path, maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    fileh.setFormatter(fmt)
    fileh.addFilter(run_filter)
    fileh.addFilter(redact)
    fileh._understudy = True  # type: ignore[attr-defined]
    root.addHandler(fileh)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"understudy.{name}")

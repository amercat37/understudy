"""Understudy — the global run lock.

The agent and the interactive noVNC login share ONE Chromium profile, and
Chromium locks that profile to a single instance. The scheduler and the dashboard
run as *separate processes*, so an in-memory lock can't coordinate them — a manual
"Run now" could fire while a scheduled run is mid-flight and the two browsers would
collide on the profile.

This is a **cross-process** advisory lock (`flock` on a file in the data dir). Both
the scheduler's runs and the dashboard's manual runs acquire it around the agent
step, so exactly one run drives the browser at a time; the rest wait their turn.

`flock` is per open-file-description, so two independent `open()`s serialize even
within one process — which is what makes it unit-testable with threads.
"""
from __future__ import annotations

import fcntl
from contextlib import contextmanager
from typing import Iterator

from .config import Settings
from .logging_setup import get_logger

log = get_logger("runlock")


class RunLockBusy(RuntimeError):
    """A non-blocking `run_lock` couldn't be acquired — a run (or interactive login)
    is currently driving the browser. Callers can surface a 'try again' message."""


def lock_path(settings: Settings):
    return settings.run_lock_path


@contextmanager
def run_lock(settings: Settings, blocking: bool = True) -> Iterator[None]:
    """Hold the exclusive run lock for the body, then release on exit. Blocks until
    acquired by default; with ``blocking=False`` it raises ``RunLockBusy`` immediately
    if another run holds it (used by 'Forget login', which must not block a request)."""
    path = lock_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "w")
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(fh.fileno(), flags)
    except BlockingIOError:
        fh.close()
        raise RunLockBusy("a run is in progress")
    try:
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

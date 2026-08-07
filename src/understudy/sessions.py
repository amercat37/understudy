"""Understudy — the interactive login launcher (noVNC).

The scheduled agent runs headless and can't clear a login form or a 2FA prompt.
The Sessions tab's **Authenticate** button starts ``scripts/login.sh`` for a
site: it opens the same persistent browser profile the agent uses on a virtual
display and serves it over noVNC, so you sign in once over an SSH tunnel and the
session is saved for the agent. Closing it shuts everything down and resumes the
tasks the login paused.

Only one interactive login runs at a time (they share one Chromium profile). The
process is started in its own session/group so **Stop** signals the whole group,
letting ``login.sh``'s cleanup trap resume the paused tasks.

The spawn is injected (``spawn``) so tests exercise the state machine without
launching a real browser stack.
"""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from .config import Settings
from .logging_setup import get_logger
from .models import SessionHealth, SessionState

log = get_logger("sessions")

# A handful of common multi-label public suffixes so "example.co.uk" collapses to
# "example.co.uk" and not "co.uk". Not exhaustive (no full PSL) — this is a display
# grouping, not a security boundary.
_TWO_LABEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "gov.uk", "ac.uk", "co.jp", "com.au", "co.nz", "co.za",
    "com.br", "com.mx", "co.in", "com.sg",
})

# Ad / analytics / tracker domains that set (HttpOnly) cookies but are never a login
# you sign into. Curated defaults — the Logins panel hides these by default (they're
# still revealable under "Show hidden"). This is a starter list, not exhaustive; the
# per-user Hide button covers the long tail. NEVER add a real consumer-login domain
# here (e.g. yahoo.com) — that's what Hide is for. A domain the agent actually reports
# via a run always shows regardless of this list.
_TRACKER_DOMAINS = frozenset({
    "doubleclick.net", "googlesyndication.com", "googleadservices.com",
    "google-analytics.com", "googletagmanager.com", "googletagservices.com",
    "adservice.google.com", "ebayadservices.com", "ebaystatic.com",
    "criteo.com", "criteo.net", "scorecardresearch.com", "adnxs.com", "adsrvr.org",
    "taboola.com", "outbrain.com", "rubiconproject.com", "pubmatic.com",
    "casalemedia.com", "bidswitch.net", "rlcdn.com", "demdex.net", "everesttech.net",
    "quantserve.com", "bluekai.com", "agkn.com", "crwdcntrl.net", "amazon-adsystem.com",
    "yieldmo.com", "3lift.com", "openx.net", "smartadserver.com", "moatads.com",
})

# spawn(argv, env) -> an object with .pid, .poll(), and (usually) a real PID.
Spawn = Callable[[list[str], dict], "subprocess.Popen"]

NOVNC_PORT = 6080  # must match scripts/login.sh


def _default_spawn(argv: list[str], env: dict) -> "subprocess.Popen":
    # start_new_session=True => new process group, so we can signal the whole
    # tree on stop and let login.sh's EXIT trap resume the paused tasks.
    return subprocess.Popen(
        argv, env=env, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


@dataclass
class LoginLauncher:
    settings: Settings
    spawn: Spawn = _default_spawn
    novnc_port: int = NOVNC_PORT
    _proc: Optional["subprocess.Popen"] = field(default=None, repr=False)
    _url: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # --- state ----------------------------------------------------------
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def status(self) -> dict:
        running = self.is_running()
        if not running:
            # a finished process is cleared so the UI shows a clean "idle" state
            self._proc = None
        return {
            "running": running,
            "url": self._url if running else "",
            "novnc_port": self.novnc_port,
            "pid": self._proc.pid if running and self._proc else None,
        }

    # --- lifecycle ------------------------------------------------------
    def start(self, url: str) -> dict:
        with self._lock:
            if self.is_running():
                return {"ok": False, "error": "a login is already running; stop it first",
                        **self.status()}
            script = self._login_script()
            if not script.exists():
                return {"ok": False, "error": f"login helper not found at {script}"}
            argv = ["bash", str(script), url or "about:blank"]
            env = dict(os.environ)
            env["UNDERSTUDY_PROFILE_DIR"] = str(self.settings.profile_dir)
            log.info("starting interactive login for %s", url or "about:blank")
            self._proc = self.spawn(argv, env)
            self._url = url or "about:blank"
            return {"ok": True, **self.status()}

    def stop(self) -> dict:
        with self._lock:
            if not self.is_running():
                self._proc = None
                return {"ok": True, "running": False}
            pid = self._proc.pid
            log.info("stopping interactive login (pid=%s)", pid)
            try:
                # Signal the whole group so login.sh's cleanup trap runs (resumes tasks).
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError) as exc:
                log.warning("could not signal login group, falling back to terminate(): %s", exc)
                try:
                    self._proc.terminate()
                except Exception:  # pragma: no cover - process already gone
                    pass
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover - stubborn child
                log.warning("login did not exit in time; killing")
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except OSError:
                    pass
            self._proc = None
            self._url = ""
            return {"ok": True, "running": False}

    def _login_script(self) -> Path:
        return self.settings.scripts_dir / "login.sh"


# ------------------------------------------------------------------ logins panel
# The Sessions page shows a unified "Logins" list. Two sources answer two
# different questions and are MERGED, not swapped:
#   * The browser profile's cookie DB proves a login *exists on disk* (presence).
#   * ``db.list_sessions`` (run-derived health) proves it *actually worked* last
#     visit (validity). Cookies alone can be stale; a run alone never fires for a
#     seeded-but-never-tasked site. Neither is sufficient by itself.

def _registrable_domain(host_key: str) -> str:
    """Collapse a cookie ``host_key`` to a registrable-ish domain for grouping.

    ``.www.ebay.com`` / ``www.ebay.com`` → ``ebay.com``. Uses a small known set of
    two-label public suffixes (``co.uk`` …); otherwise takes the last two labels.
    This is a human-facing grouping, not a security decision.
    """
    host = (host_key or "").strip().lower().lstrip(".")
    if not host:
        return ""
    labels = [p for p in host.split(".") if p]
    if len(labels) <= 2:
        return ".".join(labels)
    last_two = ".".join(labels[-2:])
    if last_two in _TWO_LABEL_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return last_two


def login_domains(profile_dir: Path) -> set[str]:
    """Registrable domains you appear to have a *login* for in the browser profile.

    Read-only, best-effort: reads ``<profile>/Default/Cookies`` (SQLite). Only the
    plaintext ``host_key`` column is read — cookie *values* are encrypted and never
    touched. A missing/locked/foreign DB yields an empty set (never raises), so a
    fresh install just shows no seeded logins.

    Filtered to domains with at least one **HttpOnly** cookie: server-set session/
    auth cookies are HttpOnly (JS can't read them), while third-party trackers a
    site embeds (criteo, doubleclick, …) set JS-readable cookies. This keeps the
    panel to sites you actually signed in to rather than every ad domain. A real
    login Understudy *uses* also surfaces via run-derived health regardless, so the
    filter only trims discovery noise, it can't hide a working login.
    """
    cookies = Path(profile_dir) / "Default" / "Cookies"
    if not cookies.exists():
        return set()
    domains: set[str] = set()
    try:
        # Open read-only via URI so we neither create the file nor take a write lock
        # against a live browser; immutable would be wrong (Chromium may be writing).
        uri = f"file:{cookies}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "SELECT DISTINCT host_key FROM cookies WHERE is_httponly=1")
            for (host_key,) in rows:
                dom = _registrable_domain(host_key or "")
                if dom:
                    domains.add(dom)
        finally:
            con.close()
    except sqlite3.Error as exc:
        # Locked, schema drift, not-a-cookie-DB — the panel degrades to health-only.
        log.warning("could not read cookie domains from %s: %s", cookies, exc)
        return set()
    return domains


@dataclass
class VerifyTracker:
    """Tracks the in-flight / last result of on-demand 'Verify login' checks, keyed
    on domain, so the Logins panel can poll for status. In-process (one Flask
    process), thread-safe — the check runs in a background thread."""

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _state: dict = field(default_factory=dict)

    def start(self, domain: str) -> None:
        with self._lock:
            self._state[domain] = {"running": True, "result": "", "message": ""}

    def finish(self, domain: str, result: str, message: str) -> None:
        with self._lock:
            self._state[domain] = {"running": False, "result": result, "message": message}

    def is_running(self, domain: str) -> bool:
        with self._lock:
            s = self._state.get(domain)
            return bool(s and s["running"])

    def snapshot(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._state.items()}


@dataclass
class LoginRow:
    """One row in the unified Logins panel, keyed on domain."""

    domain: str
    status: str          # "healthy" | "logged_out" | "seeded"
    note: str = ""
    last_checked: str = ""
    last_ok: str = ""
    hidden: bool = False        # filtered from the default view (tracker or user-hidden)
    user_hidden: bool = False   # the owner explicitly hid it (vs an auto-blocked tracker)


# How run-derived health maps onto the panel's three display states. UNKNOWN (the
# never-persisted default) and the retired EXPIRING both fall through to "seeded".
_STATE_TO_STATUS = {
    SessionState.HEALTHY: "healthy",
    SessionState.LOGGED_OUT: "logged_out",
}


def domain_key(site: str) -> str:
    """Normalize a site label / URL / domain to the registrable-domain key used to
    line up logins across cookies, health rows, and agent reports.
    ``"ebay"`` / ``"https://www.ebay.com/x"`` both reduce to ``"ebay.com"`` (or the
    bare ``"ebay"`` when no TLD is present)."""
    s = (site or "").strip().lower()
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/", 1)[0].lstrip(".")
    if s.startswith("www."):
        s = s[4:]
    return _registrable_domain(s) if "." in s else s


def merge_logins(cookie_domains: Iterable[str],
                 sessions: Iterable[SessionHealth],
                 hidden_domains: Iterable[str] = ()) -> list[LoginRow]:
    """Merge cookie-presence with run-derived health into one domain-keyed list.

    Every cookie domain starts as **seeded** (present, not yet verified — this is
    what finally makes a seeded-but-never-tasked site like eBay show up). A health
    row is overlaid onto its matching domain (**healthy** / **logged out**). A
    health row with no cookies on disk (cookies cleared, or an odd label) is kept
    as its own row so a "logged out" signal is never lost.

    Each row is flagged ``hidden`` if the owner hid it (``hidden_domains``) OR it's a
    known ad/tracker domain (``_TRACKER_DOMAINS``) that only ever appeared as a cookie
    (``seeded``) — the caller filters those out of the default view. A domain the
    agent actually reported (healthy / logged out) is never auto-hidden by the tracker
    list; only an explicit owner hide can hide it.
    """
    hidden_set = set(hidden_domains)
    rows: dict[str, LoginRow] = {
        dom: LoginRow(domain=dom, status="seeded") for dom in cookie_domains if dom
    }
    for s in sessions:
        key = domain_key(s.site)
        # Find the cookie domain this health row belongs to: exact registrable
        # match, or a bare label ("ebay") matching a domain's SLD ("ebay.com").
        target = None
        if key in rows:
            target = key
        else:
            for dom in rows:
                if key and dom.split(".", 1)[0] == key:
                    target = dom
                    break
        status = _STATE_TO_STATUS.get(s.state, "seeded")
        if target is None:
            # No cookies for this site — surface the health row on its own key so a
            # logged-out alert still shows even if the profile was wiped.
            rows[s.site or key or "?"] = LoginRow(
                domain=s.site or key or "?", status=status,
                note=s.note, last_checked=s.last_checked, last_ok=s.last_ok)
        else:
            row = rows[target]
            row.status = status
            row.note = s.note
            row.last_checked = s.last_checked
            row.last_ok = s.last_ok
    result = sorted(rows.values(), key=lambda r: r.domain)
    for r in result:
        r.user_hidden = r.domain in hidden_set
        tracker = r.domain in _TRACKER_DOMAINS and r.status == "seeded"
        r.hidden = r.user_hidden or tracker
    return result


def delete_cookies(profile_dir: Path, domain: str) -> int:
    """Delete a registrable domain's cookies from the browser profile — the real
    'forget this login' (it logs you out of / clears that site). Read-WRITE open;
    call only when no browser is driving the profile (the caller holds the run lock
    and refuses while an interactive login runs). Returns the number of rows deleted;
    tolerates a missing/locked DB (returns 0 / raises sqlite3.Error to the caller)."""
    domain = domain_key(domain)
    cookies = Path(profile_dir) / "Default" / "Cookies"
    if not domain or not cookies.exists():
        return 0
    con = sqlite3.connect(str(cookies), timeout=5.0)
    try:
        cur = con.execute(
            "DELETE FROM cookies WHERE host_key = ? OR host_key LIKE ?",
            (domain, f"%.{domain}"))
        con.commit()
        return cur.rowcount
    finally:
        con.close()

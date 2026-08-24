"""Understudy — SQLite storage (the single source of truth).

Once there is a scheduler, an MCP control server, and a web dashboard all
touching the same tasks, a flat file is unsafe. One SQLite database is the
backbone; every other component is a view onto it.

Design invariants
-----------------
* **No secrets in the database, ever.** There is deliberately no column for a
  password, token, or key. Site logins live in the browser profile on disk;
  service tokens live in the environment. A test (`test_db.py`) asserts the
  schema stays clean.
* **Append-only prompt history.** `prompt_versions` is never updated in place —
  every prompt a task has ever had is kept, with a reason and author.
* Small, explicit DAO functions instead of an ORM. Easy to read, easy to test,
  easy to change.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from .models import (
    Asset,
    CatalogItem,
    ChatMessage,
    Deliverable,
    FieldHistory,
    Finding,
    McpServer,
    Observation,
    PendingAction,
    PendingActionStatus,
    PromptProposal,
    PromptVersion,
    ProposalStatus,
    Run,
    RunStatus,
    SessionHealth,
    SessionState,
    Task,
    TaskMode,
    now_utc,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT UNIQUE NOT NULL,
    prompt        TEXT NOT NULL,
    schedule      TEXT NOT NULL,
    mode          TEXT NOT NULL DEFAULT 'read',
    capabilities  TEXT NOT NULL DEFAULT 'web',   -- comma-separated
    enabled       INTEGER NOT NULL DEFAULT 1,
    allow_self_edits INTEGER NOT NULL DEFAULT 0,   -- may propose its own prompt?
    max_self_edits_per_day INTEGER,                -- NULL = inherit global default
    private_email_tag TEXT NOT NULL DEFAULT '',    -- gmail plus-tag for the Send Private Emails connector
    email_mode    TEXT NOT NULL DEFAULT 'inherit',  -- inherit | always | never (per-task email switch)
    allow_private_email INTEGER NOT NULL DEFAULT 0,  -- "Send Private Emails" connector (agent delivers docs to self)
    tracked_fields TEXT NOT NULL DEFAULT '',         -- comma-separated attribute names journaled over time
    prompt_version INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prompt_versions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    version    INTEGER NOT NULL,
    prompt     TEXT NOT NULL,
    reason     TEXT NOT NULL DEFAULT 'initial',
    author     TEXT NOT NULL DEFAULT 'human',
    diff       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(task_id, version)
);

CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    run_id       TEXT UNIQUE NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    started_at   TEXT NOT NULL,
    finished_at  TEXT NOT NULL DEFAULT '',
    duration_s   REAL NOT NULL DEFAULT 0,
    summary      TEXT NOT NULL DEFAULT '',
    detail       TEXT NOT NULL DEFAULT '',
    new_findings INTEGER NOT NULL DEFAULT 0,
    cost_usd     REAL NOT NULL DEFAULT 0,
    error        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS findings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    run_id      TEXT NOT NULL,
    key         TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    UNIQUE(task_id, key)
);

CREATE TABLE IF NOT EXISTS sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    site         TEXT UNIQUE NOT NULL,
    state        TEXT NOT NULL DEFAULT 'unknown',
    last_ok      TEXT NOT NULL DEFAULT '',
    last_checked TEXT NOT NULL,
    note         TEXT NOT NULL DEFAULT ''
);

-- The vault. Values are Fernet-encrypted JSON (the `ciphertext` column is
-- opaque); the encryption key lives outside the DB (see vault.py). `meta` holds
-- only non-secret display info (e.g. a username, an ssh host). No plaintext
-- secret is ever stored here.
CREATE TABLE IF NOT EXISTS secrets (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT UNIQUE NOT NULL,
    kind       TEXT NOT NULL,               -- system | site_login | ssh_key | api_key | totp
    ciphertext TEXT NOT NULL,               -- encrypted JSON; opaque
    meta       TEXT NOT NULL DEFAULT '{}',  -- non-secret display metadata (json)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Operational config editable from the dashboard (safety_mode, slack_enabled,
-- the hashed dashboard password, …). Non-secret; plain key/value.
CREATE TABLE IF NOT EXISTS config (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Which vault secrets a task is allowed to use (least privilege). A run is
-- handed only the secrets bound here — nothing else in the vault is reachable.
CREATE TABLE IF NOT EXISTS task_credentials (
    task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    secret_name TEXT NOT NULL,
    PRIMARY KEY (task_id, secret_name)
);

-- Self-proposed prompt improvements, awaiting your accept/decline. Nothing here
-- is ever applied automatically; accepting one writes a new author='self' row
-- into prompt_versions (see apply_proposal).
CREATE TABLE IF NOT EXISTS prompt_proposals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    run_id          TEXT NOT NULL,
    proposed_prompt TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'pending',  -- pending | accepted | declined
    created_at      TEXT NOT NULL,
    decided_at      TEXT NOT NULL DEFAULT ''
);

-- Write actions a task wants to take, awaiting the owner's approval (confirm-before-
-- irreversible). A plan run stores these with NO write tools; nothing is carried out
-- until the owner Accepts, which authorizes a scoped execute run.
CREATE TABLE IF NOT EXISTS pending_actions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    run_id       TEXT NOT NULL,
    capability   TEXT NOT NULL DEFAULT '',
    description  TEXT NOT NULL,
    detail       TEXT NOT NULL DEFAULT '',
    params       TEXT NOT NULL DEFAULT '{}',   -- JSON: structured params for app-mediated actions
    irreversible INTEGER NOT NULL DEFAULT 1,
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|declined|done|failed
    created_at   TEXT NOT NULL,
    decided_at   TEXT NOT NULL DEFAULT ''
);

-- The ledger: the last-known set of items a task watches. Each run reports the
-- full current set; the app diffs against this to detect adds/changes/removes.
-- This is the durable state-of-record — Claude stays the per-run reasoner.
CREATE TABLE IF NOT EXISTS observations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    item_key    TEXT NOT NULL,                 -- stable id for the watched item
    title       TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL DEFAULT '',
    attributes  TEXT NOT NULL DEFAULT '{}',    -- json of the watched fields
    fingerprint TEXT NOT NULL DEFAULT '',       -- hash of attributes (change detection)
    status      TEXT NOT NULL DEFAULT 'active', -- active | removed
    miss_count  INTEGER NOT NULL DEFAULT 0,     -- consecutive runs unseen (removal debounce)
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE(task_id, item_key)
);

-- Append-on-change journal of tracked attribute values (opt-in per task via
-- tasks.tracked_fields). One row per value change of a tracked field, so "has this
-- drifted over 30 days" is queryable. Written ONLY on a successful observation run
-- and never touches change detection or the notify decision (a pure sidecar). Rows
-- outlive the observation itself, so a removed item keeps its history.
CREATE TABLE IF NOT EXISTS observation_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    item_key    TEXT NOT NULL,
    field       TEXT NOT NULL,
    value       TEXT NOT NULL DEFAULT '',
    run_id      TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL
);

-- Persistent catalog for opt-in "tracked collection" tasks (tasks.catalog=1). Unlike
-- observations (the live set, pruned when unreported), catalog rows are DURABLE: an
-- item that stops being reported is marked status='gone', never deleted, so the full
-- set of everything ever seen stays browsable and dedupe survives across runs.
-- `fields` is the agent-observed attribute JSON; owner_status/owner_notes are owner-set
-- (dashboard) and NEVER touched by a run. A pure sidecar — never affects change
-- detection or the notify decision. See catalog.py.
CREATE TABLE IF NOT EXISTS catalog_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    item_key     TEXT NOT NULL,                  -- stable dedupe key (agent-assigned)
    title        TEXT NOT NULL DEFAULT '',
    url          TEXT NOT NULL DEFAULT '',
    fields       TEXT NOT NULL DEFAULT '{}',     -- json of the agent-observed attributes
    status       TEXT NOT NULL DEFAULT 'active', -- active | gone
    owner_status TEXT NOT NULL DEFAULT '',       -- owner-set (applied|interviewing|…)
    owner_notes  TEXT NOT NULL DEFAULT '',       -- owner-set free text
    last_run_id  TEXT NOT NULL DEFAULT '',
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE(task_id, item_key)
);

-- Reference documents/datasets the agent uses (resume, product catalog). NOT
-- secrets — plain content, editable in the UI, materialized into a task's folder
-- at run time. Bound to tasks via task_assets (least privilege, like credentials).
CREATE TABLE IF NOT EXISTS assets (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT UNIQUE NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'document',
    content      TEXT NOT NULL DEFAULT '',           -- the TEXT the agent sees (extracted for binaries)
    content_type TEXT NOT NULL DEFAULT 'text/plain', -- mime of the original upload
    blob         TEXT NOT NULL DEFAULT '',           -- base64 of the original bytes (binary uploads only)
    meta         TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_assets (
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    asset_name TEXT NOT NULL,
    PRIMARY KEY (task_id, asset_name)
);

-- Documents the agent produced during a run (e.g. a tailored resume), optionally
-- delivered to you by email.
CREATE TABLE IF NOT EXISTS deliverables (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    run_id       TEXT NOT NULL,
    name         TEXT NOT NULL,
    content      TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT 'text/plain',
    blob         TEXT NOT NULL DEFAULT '',           -- base64 bytes for rendered binaries
    delivered    INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL
);

-- Per-task chat conversation ("chat about this task"). The app owns the history;
-- each turn is a fresh reasoner call fed this history + the task's live state.
CREATE TABLE IF NOT EXISTS chat_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,                  -- user | assistant
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Remote MCP servers the agent may use (Memory Vault, Mealie, …). `mode` is the
-- per-server read/write toggle. Non-secret auth config here; the secret lives in
-- the vault under `mcp:<name>`. `tools` is a cached display list, not enforcement
-- (gating is server-level via mcp__<name>).
CREATE TABLE IF NOT EXISTS mcp_servers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT UNIQUE NOT NULL,
    url        TEXT NOT NULL,
    mode       TEXT NOT NULL DEFAULT 'write',   -- 'read' | 'write' (write = gated)
    enabled    INTEGER NOT NULL DEFAULT 1,
    auth_kind  TEXT NOT NULL DEFAULT 'none',    -- none | bearer | m2m
    auth       TEXT NOT NULL DEFAULT '{}',      -- non-secret auth config (json)
    tools      TEXT NOT NULL DEFAULT '[]',      -- cached tool names (json, display only)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_mcp_servers (
    task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    server_name TEXT NOT NULL,
    PRIMARY KEY (task_id, server_name)
);

CREATE INDEX IF NOT EXISTS idx_runs_task ON runs(task_id, started_at);
CREATE INDEX IF NOT EXISTS idx_findings_task ON findings(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_proposals_task ON prompt_proposals(task_id, status);
CREATE INDEX IF NOT EXISTS idx_pending_actions_task ON pending_actions(task_id, status);
CREATE INDEX IF NOT EXISTS idx_observations_task ON observations(task_id, status);
CREATE INDEX IF NOT EXISTS idx_obs_history ON observation_history(task_id, item_key, field, observed_at);
CREATE INDEX IF NOT EXISTS idx_catalog_task ON catalog_items(task_id, status, last_seen);
CREATE INDEX IF NOT EXISTS idx_chat_task ON chat_messages(task_id, created_at);
"""

# Additive column migrations for databases created before a column existed.
# Each entry: (table, column, "ALTER TABLE … ADD COLUMN …"). Safe to run every
# boot — we only add a column when it's missing.
_MIGRATIONS = [
    ("tasks", "allow_self_edits",
     "ALTER TABLE tasks ADD COLUMN allow_self_edits INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "max_self_edits_per_day",
     "ALTER TABLE tasks ADD COLUMN max_self_edits_per_day INTEGER"),
    ("tasks", "private_email_tag",
     "ALTER TABLE tasks ADD COLUMN private_email_tag TEXT NOT NULL DEFAULT ''"),
    ("tasks", "email_mode",
     "ALTER TABLE tasks ADD COLUMN email_mode TEXT NOT NULL DEFAULT 'inherit'"),
    ("tasks", "allow_private_email",
     "ALTER TABLE tasks ADD COLUMN allow_private_email INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "tracked_fields",
     "ALTER TABLE tasks ADD COLUMN tracked_fields TEXT NOT NULL DEFAULT ''"),
    ("tasks", "catalog",
     "ALTER TABLE tasks ADD COLUMN catalog INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "catalog_identity",
     "ALTER TABLE tasks ADD COLUMN catalog_identity TEXT NOT NULL DEFAULT ''"),
    ("tasks", "agent_timeout_s",
     "ALTER TABLE tasks ADD COLUMN agent_timeout_s INTEGER"),   # NULL = inherit global
    ("tasks", "slack_mode",
     "ALTER TABLE tasks ADD COLUMN slack_mode TEXT NOT NULL DEFAULT 'inherit'"),  # inherit | never
    ("assets", "content_type",
     "ALTER TABLE assets ADD COLUMN content_type TEXT NOT NULL DEFAULT 'text/plain'"),
    ("assets", "blob",
     "ALTER TABLE assets ADD COLUMN blob TEXT NOT NULL DEFAULT ''"),
    ("deliverables", "content_type",
     "ALTER TABLE deliverables ADD COLUMN content_type TEXT NOT NULL DEFAULT 'text/plain'"),
    ("deliverables", "blob",
     "ALTER TABLE deliverables ADD COLUMN blob TEXT NOT NULL DEFAULT ''"),
    ("observations", "miss_count",
     "ALTER TABLE observations ADD COLUMN miss_count INTEGER NOT NULL DEFAULT 0"),
    ("pending_actions", "params",
     "ALTER TABLE pending_actions ADD COLUMN params TEXT NOT NULL DEFAULT '{}'"),
]

# Columns that must never exist — a guard the test suite checks.
FORBIDDEN_COLUMNS = {"password", "secret", "token", "api_key", "apikey", "credential"}


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Three processes (scheduler, dashboard, slack listener) plus the web thread
    # pool all open write connections; WAL allows concurrent readers, and a
    # generous busy_timeout lets a brief writer contention resolve instead of
    # surfacing "database is locked".
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        _run_migrations(conn)
        conn.commit()
    finally:
        conn.close()


def _run_migrations(conn: sqlite3.Connection) -> None:
    """Add columns that fresh schemas have but older databases lack."""
    for table, column, ddl in _MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(ddl)


@contextmanager
def cursor(db_path: Path, immediate: bool = False) -> Iterator[sqlite3.Cursor]:
    """A committed cursor. `immediate=True` takes the write lock up front
    (BEGIN IMMEDIATE) so a read-then-write that derives a value from the current
    state (e.g. the next prompt version) is serialized against concurrent writers
    instead of racing to a UNIQUE-constraint collision."""
    conn = connect(db_path)
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn.cursor()
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------- tasks
def _row_to_task(r: sqlite3.Row) -> Task:
    return Task(
        id=r["id"],
        name=r["name"],
        prompt=r["prompt"],
        schedule=r["schedule"],
        mode=TaskMode(r["mode"]),
        capabilities=[c for c in r["capabilities"].split(",") if c],
        enabled=bool(r["enabled"]),
        allow_self_edits=bool(r["allow_self_edits"]),
        max_self_edits_per_day=r["max_self_edits_per_day"],
        private_email_tag=(r["private_email_tag"] if "private_email_tag" in r.keys() else ""),
        email_mode=(r["email_mode"] if "email_mode" in r.keys() else "inherit"),
        slack_mode=(r["slack_mode"] if "slack_mode" in r.keys() else "inherit"),
        allow_private_email=bool(r["allow_private_email"] if "allow_private_email" in r.keys() else 0),
        tracked_fields=([f for f in r["tracked_fields"].split(",") if f]
                        if "tracked_fields" in r.keys() and r["tracked_fields"] else []),
        catalog=bool(r["catalog"] if "catalog" in r.keys() else 0),
        catalog_identity=([f for f in r["catalog_identity"].split(",") if f]
                          if "catalog_identity" in r.keys() and r["catalog_identity"] else []),
        agent_timeout_s=(r["agent_timeout_s"] if "agent_timeout_s" in r.keys() else None),
        prompt_version=r["prompt_version"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


def upsert_task(db_path: Path, task: Task) -> int:
    """Insert or update a task by name. Returns the task id. Records an initial
    prompt version on first insert; records a new version if the prompt changed."""
    caps = ",".join(task.capabilities)
    tracked = ",".join(task.tracked_fields)
    cat_identity = ",".join(task.catalog_identity)
    # immediate: the prompt-version counter is derived read-then-write; take the
    # write lock up front so two concurrent edits of one task can't both compute
    # the same next version and collide on UNIQUE(task_id, version).
    with cursor(db_path, immediate=True) as cur:
        row = cur.execute("SELECT id, prompt, prompt_version FROM tasks WHERE name=?", (task.name,)).fetchone()
        if row is None:
            cur.execute(
                """INSERT INTO tasks(name, prompt, schedule, mode, capabilities,
                                     enabled, allow_self_edits, max_self_edits_per_day,
                                     private_email_tag, email_mode, slack_mode, allow_private_email,
                                     tracked_fields, catalog, catalog_identity, agent_timeout_s,
                                     prompt_version, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task.name, task.prompt, task.schedule, task.mode.value, caps,
                 int(task.enabled), int(task.allow_self_edits), task.max_self_edits_per_day,
                 task.private_email_tag, task.email_mode, task.slack_mode, int(task.allow_private_email),
                 tracked, int(task.catalog), cat_identity, task.agent_timeout_s,
                 1, task.created_at, task.updated_at),
            )
            task_id = cur.lastrowid
            cur.execute(
                """INSERT INTO prompt_versions(task_id, version, prompt, reason, author, diff, created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (task_id, 1, task.prompt, "initial", "human", "", now_utc()),
            )
            return task_id

        task_id = row["id"]
        version = row["prompt_version"]
        if row["prompt"] != task.prompt:
            version += 1
            cur.execute(
                """INSERT INTO prompt_versions(task_id, version, prompt, reason, author, diff, created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (task_id, version, task.prompt, "edited via dashboard", "human", "", now_utc()),
            )
        cur.execute(
            """UPDATE tasks SET prompt=?, schedule=?, mode=?, capabilities=?,
                                enabled=?, allow_self_edits=?, max_self_edits_per_day=?,
                                private_email_tag=?, email_mode=?, slack_mode=?, allow_private_email=?,
                                tracked_fields=?, catalog=?, catalog_identity=?, agent_timeout_s=?,
                                prompt_version=?, updated_at=? WHERE id=?""",
            (task.prompt, task.schedule, task.mode.value, caps,
             int(task.enabled), int(task.allow_self_edits), task.max_self_edits_per_day,
             task.private_email_tag, task.email_mode, task.slack_mode, int(task.allow_private_email),
             tracked, int(task.catalog), cat_identity, task.agent_timeout_s,
             version, now_utc(), task_id),
        )
        return task_id


def get_task(db_path: Path, name: str) -> Optional[Task]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM tasks WHERE name=?", (name,)).fetchone()
        return _row_to_task(r) if r else None


def list_tasks(db_path: Path, enabled_only: bool = False) -> list[Task]:
    q = "SELECT * FROM tasks"
    if enabled_only:
        q += " WHERE enabled=1"
    q += " ORDER BY name"
    with cursor(db_path) as cur:
        return [_row_to_task(r) for r in cur.execute(q).fetchall()]


def set_task_enabled(db_path: Path, name: str, enabled: bool) -> None:
    with cursor(db_path) as cur:
        cur.execute("UPDATE tasks SET enabled=?, updated_at=? WHERE name=?",
                    (int(enabled), now_utc(), name))


def delete_task(db_path: Path, name: str) -> None:
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM tasks WHERE name=?", (name,))


def list_prompt_versions(db_path: Path, task_id: int) -> list[PromptVersion]:
    with cursor(db_path) as cur:
        rows = cur.execute(
            "SELECT * FROM prompt_versions WHERE task_id=? ORDER BY version DESC", (task_id,)
        ).fetchall()
        return [
            PromptVersion(id=r["id"], task_id=r["task_id"], version=r["version"],
                          prompt=r["prompt"], reason=r["reason"], author=r["author"],
                          diff=r["diff"], created_at=r["created_at"])
            for r in rows
        ]


# ---------------------------------------------------------------------- runs
def create_run(db_path: Path, run: Run) -> int:
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO runs(task_id, run_id, status, started_at)
               VALUES(?,?,?,?)""",
            (run.task_id, run.run_id, run.status.value, run.started_at),
        )
        return cur.lastrowid


def update_run_status(db_path: Path, run_id: str, status: RunStatus) -> None:
    """Interim status update (e.g. pending -> running once the run lock is held)."""
    with cursor(db_path) as cur:
        cur.execute("UPDATE runs SET status=? WHERE run_id=?", (status.value, run_id))


def finish_run(db_path: Path, run: Run) -> None:
    with cursor(db_path) as cur:
        cur.execute(
            """UPDATE runs SET status=?, finished_at=?, duration_s=?, summary=?,
                               detail=?, new_findings=?, cost_usd=?, error=?
               WHERE run_id=?""",
            (run.status.value, run.finished_at, run.duration_s, run.summary,
             run.detail, run.new_findings, run.cost_usd, run.error, run.run_id),
        )


def _row_to_run(r: sqlite3.Row) -> Run:
    return Run(
        id=r["id"], task_id=r["task_id"], run_id=r["run_id"],
        status=RunStatus(r["status"]), started_at=r["started_at"],
        finished_at=r["finished_at"], duration_s=r["duration_s"], summary=r["summary"],
        detail=r["detail"], new_findings=r["new_findings"], cost_usd=r["cost_usd"],
        error=r["error"],
    )


def get_run(db_path: Path, run_id: str) -> Optional[Run]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return _row_to_run(r) if r else None


def recent_runs(db_path: Path, limit: int = 50, task_id: Optional[int] = None) -> list[Run]:
    with cursor(db_path) as cur:
        if task_id is not None:
            rows = cur.execute(
                "SELECT * FROM runs WHERE task_id=? ORDER BY started_at DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        else:
            rows = cur.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_row_to_run(r) for r in rows]


# ------------------------------------------------------------------ findings
def find_finding(db_path: Path, task_id: int, key: str) -> Optional[Finding]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM findings WHERE task_id=? AND key=?", (task_id, key)).fetchone()
        if not r:
            return None
        return Finding(id=r["id"], task_id=r["task_id"], run_id=r["run_id"], key=r["key"],
                       title=r["title"], body=r["body"], url=r["url"],
                       fingerprint=r["fingerprint"], created_at=r["created_at"])


def upsert_finding(db_path: Path, f: Finding) -> None:
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO findings(task_id, run_id, key, title, body, url, fingerprint, created_at)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(task_id, key) DO UPDATE SET
                   run_id=excluded.run_id, title=excluded.title, body=excluded.body,
                   url=excluded.url, fingerprint=excluded.fingerprint""",
            (f.task_id, f.run_id, f.key, f.title, f.body, f.url, f.fingerprint, f.created_at),
        )


# ------------------------------------------------------------------ sessions
def upsert_session(db_path: Path, s: SessionHealth) -> None:
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO sessions(site, state, last_ok, last_checked, note)
               VALUES(?,?,?,?,?)
               ON CONFLICT(site) DO UPDATE SET
                   state=excluded.state, last_ok=excluded.last_ok,
                   last_checked=excluded.last_checked, note=excluded.note""",
            (s.site, s.state.value, s.last_ok, s.last_checked, s.note),
        )


def get_session(db_path: Path, site: str) -> Optional[SessionHealth]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM sessions WHERE site=?", (site,)).fetchone()
        if not r:
            return None
        return SessionHealth(id=r["id"], site=r["site"], state=SessionState(r["state"]),
                             last_ok=r["last_ok"], last_checked=r["last_checked"], note=r["note"])


def delete_session(db_path: Path, site: str) -> None:
    """Remove a session-health row (e.g. when a login is 'forgotten')."""
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM sessions WHERE site=?", (site,))


def list_sessions(db_path: Path) -> list[SessionHealth]:
    with cursor(db_path) as cur:
        rows = cur.execute("SELECT * FROM sessions ORDER BY site").fetchall()
        return [
            SessionHealth(id=r["id"], site=r["site"], state=SessionState(r["state"]),
                          last_ok=r["last_ok"], last_checked=r["last_checked"], note=r["note"])
            for r in rows
        ]


# ---------------------------------------------------- task ↔ credential binding
def set_task_credentials(db_path: Path, task_id: int, secret_names: list[str]) -> None:
    """Replace the full set of secrets a task may use (least privilege)."""
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM task_credentials WHERE task_id=?", (task_id,))
        for name in secret_names:
            if name:
                cur.execute(
                    "INSERT OR IGNORE INTO task_credentials(task_id, secret_name) VALUES(?,?)",
                    (task_id, name),
                )


def delete_secret_bindings(db_path: Path, secret_name: str) -> None:
    """Remove a secret's per-task bindings — call when the secret is deleted from
    the vault, so no task is left pointing at a credential that no longer exists
    (mirrors how delete_asset / delete_mcp_server clean up their binding tables)."""
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM task_credentials WHERE secret_name=?", (secret_name,))


def list_task_credentials(db_path: Path, task_id: int) -> list[str]:
    with cursor(db_path) as cur:
        rows = cur.execute(
            "SELECT secret_name FROM task_credentials WHERE task_id=? ORDER BY secret_name",
            (task_id,),
        ).fetchall()
        return [r["secret_name"] for r in rows]


# ------------------------------------------------- self-proposed prompt changes
def _row_to_proposal(r: sqlite3.Row) -> PromptProposal:
    return PromptProposal(
        id=r["id"], task_id=r["task_id"], run_id=r["run_id"],
        proposed_prompt=r["proposed_prompt"], reason=r["reason"],
        status=ProposalStatus(r["status"]), created_at=r["created_at"],
        decided_at=r["decided_at"],
    )


def create_proposal(db_path: Path, p: PromptProposal) -> int:
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO prompt_proposals(task_id, run_id, proposed_prompt, reason,
                                            status, created_at, decided_at)
               VALUES(?,?,?,?,?,?,?)""",
            (p.task_id, p.run_id, p.proposed_prompt, p.reason,
             p.status.value, p.created_at, p.decided_at),
        )
        return cur.lastrowid


def get_proposal(db_path: Path, proposal_id: int) -> Optional[PromptProposal]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM prompt_proposals WHERE id=?", (proposal_id,)).fetchone()
        return _row_to_proposal(r) if r else None


def list_proposals(db_path: Path, task_id: Optional[int] = None,
                   status: Optional[ProposalStatus] = None) -> list[PromptProposal]:
    q = "SELECT * FROM prompt_proposals"
    conds, args = [], []
    if task_id is not None:
        conds.append("task_id=?"); args.append(task_id)
    if status is not None:
        conds.append("status=?"); args.append(status.value)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY created_at DESC"
    with cursor(db_path) as cur:
        return [_row_to_proposal(r) for r in cur.execute(q, args).fetchall()]


def count_proposals_today(db_path: Path, task_id: int, day_prefix: str) -> int:
    """How many proposals this task has made today (created_at starts with the
    given ISO date, e.g. '2026-07-30'). Used to enforce the daily rate limit."""
    with cursor(db_path) as cur:
        r = cur.execute(
            "SELECT COUNT(*) AS n FROM prompt_proposals WHERE task_id=? AND created_at LIKE ?",
            (task_id, day_prefix + "%"),
        ).fetchone()
        return r["n"]


def decide_proposal(db_path: Path, proposal_id: int, status: ProposalStatus) -> None:
    with cursor(db_path) as cur:
        cur.execute(
            "UPDATE prompt_proposals SET status=?, decided_at=? WHERE id=?",
            (status.value, now_utc(), proposal_id),
        )


# ---- pending actions (confirm-before-irreversible) ------------------------------

def _row_to_pending_action(r) -> PendingAction:
    try:
        params = json.loads(r["params"]) if r["params"] else {}
        if not isinstance(params, dict):
            params = {}
    except (json.JSONDecodeError, TypeError):
        params = {}
    return PendingAction(
        id=r["id"], task_id=r["task_id"], run_id=r["run_id"],
        capability=r["capability"], description=r["description"], detail=r["detail"],
        params=params, irreversible=bool(r["irreversible"]),
        status=PendingActionStatus(r["status"]),
        created_at=r["created_at"], decided_at=r["decided_at"],
    )


def create_pending_action(db_path: Path, a: PendingAction) -> int:
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO pending_actions(task_id, run_id, capability, description, detail,
                                           params, irreversible, status, created_at, decided_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (a.task_id, a.run_id, a.capability, a.description, a.detail,
             json.dumps(a.params or {}), 1 if a.irreversible else 0, a.status.value,
             a.created_at, a.decided_at),
        )
        return cur.lastrowid


def get_pending_action(db_path: Path, action_id: int) -> Optional[PendingAction]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        return _row_to_pending_action(r) if r else None


def list_pending_actions(db_path: Path, task_id: Optional[int] = None,
                         status: Optional[PendingActionStatus] = None) -> list[PendingAction]:
    q = "SELECT * FROM pending_actions"
    conds, args = [], []
    if task_id is not None:
        conds.append("task_id=?"); args.append(task_id)
    if status is not None:
        conds.append("status=?"); args.append(status.value)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY created_at DESC"
    with cursor(db_path) as cur:
        return [_row_to_pending_action(r) for r in cur.execute(q, args).fetchall()]


def action_counts_by_task(db_path: Path) -> "dict[int, dict]":
    """Per-task counts of OPEN pending actions: {task_id: {'pending': n, 'approved': m}}.
    Drives the main tasks page badges so approvals are visible without opening each task."""
    out: "dict[int, dict]" = {}
    with cursor(db_path) as cur:
        rows = cur.execute(
            "SELECT task_id, status, COUNT(*) AS n FROM pending_actions "
            "WHERE status IN ('pending','approved') GROUP BY task_id, status"
        ).fetchall()
    for r in rows:
        out.setdefault(r["task_id"], {"pending": 0, "approved": 0})[r["status"]] = r["n"]
    return out


def decide_pending_action(db_path: Path, action_id: int,
                          status: PendingActionStatus) -> Optional[PendingAction]:
    """Move a PENDING action to approved/declined (atomic — only from pending), or record
    a terminal done/failed. Returns the updated row, or None if the transition didn't apply."""
    with cursor(db_path) as cur:
        cur.execute("BEGIN IMMEDIATE")
        r = cur.execute("SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        if not r:
            return None
        # Owner decisions only apply to a not-yet-run action; return None if it no longer
        # applies (already decided / raced) so the caller knows and must not act.
        if status == PendingActionStatus.APPROVED and r["status"] != PendingActionStatus.PENDING.value:
            return None
        if status == PendingActionStatus.DECLINED and r["status"] not in (
                PendingActionStatus.PENDING.value, PendingActionStatus.APPROVED.value):
            return None  # can still un-approve (decline) a not-yet-run APPROVED action
        cur.execute(
            "UPDATE pending_actions SET status=?, decided_at=? WHERE id=?",
            (status.value, now_utc(), action_id),
        )
        r = cur.execute("SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        return _row_to_pending_action(r)


def apply_proposal(db_path: Path, proposal_id: int) -> Optional[Task]:
    """Accept a pending proposal: mark it accepted and record its prompt as a new
    author='self' version on the task (nothing was applied before this call).
    Returns the updated task, or None if the proposal is missing/not pending."""
    now = now_utc()
    with cursor(db_path) as cur:
        pr = cur.execute("SELECT * FROM prompt_proposals WHERE id=?", (proposal_id,)).fetchone()
        if not pr or pr["status"] != ProposalStatus.PENDING.value:
            return None
        # Atomically CLAIM the proposal first: only one concurrent caller flips it
        # from pending. A second click matches 0 rows and bails — so two accepts
        # can't both bump to the same prompt_version and hit the UNIQUE constraint.
        cur.execute(
            "UPDATE prompt_proposals SET status=?, decided_at=? WHERE id=? AND status=?",
            (ProposalStatus.ACCEPTED.value, now, proposal_id, ProposalStatus.PENDING.value),
        )
        if cur.rowcount != 1:
            return None
        trow = cur.execute("SELECT * FROM tasks WHERE id=?", (pr["task_id"],)).fetchone()
        if not trow:
            return None
        version = trow["prompt_version"] + 1
        cur.execute(
            """INSERT INTO prompt_versions(task_id, version, prompt, reason, author, diff, created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (pr["task_id"], version, pr["proposed_prompt"],
             pr["reason"] or "accepted self-proposal", "self", "", now),
        )
        cur.execute(
            "UPDATE tasks SET prompt=?, prompt_version=?, updated_at=? WHERE id=?",
            (pr["proposed_prompt"], version, now, pr["task_id"]),
        )
        return _row_to_task(cur.execute("SELECT * FROM tasks WHERE id=?", (pr["task_id"],)).fetchone())


# ------------------------------------------------------------ observations (ledger)
def _row_to_observation(r: sqlite3.Row) -> Observation:
    keys = r.keys()
    return Observation(
        id=r["id"], task_id=r["task_id"], item_key=r["item_key"], title=r["title"],
        url=r["url"], attributes=json.loads(r["attributes"] or "{}"),
        fingerprint=r["fingerprint"], status=r["status"],
        # tolerate a pre-migration row read mid-upgrade (column absent) → default 0
        miss_count=r["miss_count"] if "miss_count" in keys else 0,
        first_seen=r["first_seen"], last_seen=r["last_seen"], updated_at=r["updated_at"],
    )


def list_observations(db_path: Path, task_id: int, active_only: bool = False,
                      status: Optional[str] = None, limit: Optional[int] = None) -> list[Observation]:
    q = "SELECT * FROM observations WHERE task_id=?"
    params: list = [task_id]
    if active_only:
        q += " AND status='active'"
    elif status:
        q += " AND status=?"
        params.append(status)
    q += " ORDER BY last_seen DESC"
    if limit is not None:
        q += " LIMIT ?"
        params.append(limit)
    with cursor(db_path) as cur:
        return [_row_to_observation(r) for r in cur.execute(q, tuple(params)).fetchall()]


def count_observations(db_path: Path, task_id: int, status: Optional[str] = None) -> int:
    q = "SELECT COUNT(*) AS n FROM observations WHERE task_id=?"
    params: list = [task_id]
    if status:
        q += " AND status=?"
        params.append(status)
    with cursor(db_path) as cur:
        return cur.execute(q, tuple(params)).fetchone()["n"]


def get_observation(db_path: Path, task_id: int, item_key: str) -> Optional[Observation]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM observations WHERE task_id=? AND item_key=?",
                        (task_id, item_key)).fetchone()
        return _row_to_observation(r) if r else None


def upsert_observation(db_path: Path, obs: Observation) -> None:
    now = now_utc()
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO observations(task_id, item_key, title, url, attributes,
                    fingerprint, status, miss_count, first_seen, last_seen, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(task_id, item_key) DO UPDATE SET
                    title=excluded.title, url=excluded.url, attributes=excluded.attributes,
                    fingerprint=excluded.fingerprint, status=excluded.status,
                    miss_count=excluded.miss_count,
                    last_seen=excluded.last_seen, updated_at=excluded.updated_at""",
            (obs.task_id, obs.item_key, obs.title, obs.url, json.dumps(obs.attributes),
             obs.fingerprint, obs.status, obs.miss_count, obs.first_seen, obs.last_seen, now),
        )


def set_observation_miss(db_path: Path, task_id: int, item_key: str, miss_count: int) -> None:
    """Record that an active item was unseen this run (removal debounce). The item
    stays active — the ledger only reports it gone once the streak is confirmed."""
    now = now_utc()
    with cursor(db_path) as cur:
        cur.execute(
            "UPDATE observations SET miss_count=?, updated_at=? WHERE task_id=? AND item_key=?",
            (miss_count, now, task_id, item_key),
        )


def delete_observation(db_path: Path, task_id: int, item_key: str) -> None:
    """Remove an item from the stored set (hybrid Model B pruning: the agent's
    reported state is authoritative, so an item it no longer reports is dropped)."""
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM observations WHERE task_id=? AND item_key=?",
                    (task_id, item_key))


def mark_observation_removed(db_path: Path, task_id: int, item_key: str) -> None:
    # Reset miss_count so that if the item ever reappears and then leaves again, the
    # debounce starts fresh rather than firing "gone" on the first absence.
    now = now_utc()
    with cursor(db_path) as cur:
        cur.execute(
            "UPDATE observations SET status='removed', miss_count=0, updated_at=? "
            "WHERE task_id=? AND item_key=?",
            (now, task_id, item_key),
        )


# --------------------------------------------------- observation history (journal)
def _row_to_field_history(r: sqlite3.Row) -> FieldHistory:
    return FieldHistory(
        id=r["id"], task_id=r["task_id"], item_key=r["item_key"], field=r["field"],
        value=r["value"], run_id=r["run_id"], observed_at=r["observed_at"],
    )


def append_field_history(db_path: Path, task_id: int, item_key: str, field: str,
                         value: str, run_id: str) -> None:
    """Append one journaled value of a tracked field. Callers only invoke this on a
    successful observation run and only when the value actually changed (or first
    sight) — this fn just records; the change/first-sight test lives in the ledger."""
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO observation_history(task_id, item_key, field, value, run_id, observed_at)
               VALUES(?,?,?,?,?,?)""",
            (task_id, item_key, field, value, run_id, now_utc()),
        )


def list_field_history(db_path: Path, task_id: int, item_key: Optional[str] = None,
                       field: Optional[str] = None, limit: Optional[int] = None) -> list[FieldHistory]:
    """Journaled values for a task, newest first — optionally scoped to one item/field."""
    q = "SELECT * FROM observation_history WHERE task_id=?"
    params: list = [task_id]
    if item_key is not None:
        q += " AND item_key=?"
        params.append(item_key)
    if field is not None:
        q += " AND field=?"
        params.append(field)
    q += " ORDER BY observed_at DESC, id DESC"
    if limit is not None:
        q += " LIMIT ?"
        params.append(limit)
    with cursor(db_path) as cur:
        return [_row_to_field_history(r) for r in cur.execute(q, tuple(params)).fetchall()]


def prune_field_history(db_path: Path, task_id: int, item_key: str, field: str, keep: int) -> int:
    """Keep only the newest `keep` journaled values for one (item, field); drop older.
    keep<=0 means keep all. Returns how many rows were deleted."""
    if keep <= 0:
        return 0
    with cursor(db_path) as cur:
        cur.execute(
            """DELETE FROM observation_history
               WHERE task_id=? AND item_key=? AND field=? AND id NOT IN (
                   SELECT id FROM observation_history
                   WHERE task_id=? AND item_key=? AND field=?
                   ORDER BY observed_at DESC, id DESC LIMIT ?)""",
            (task_id, item_key, field, task_id, item_key, field, keep),
        )
        return cur.rowcount


# --------------------------------------------------- catalog (tracked collection)
def _row_to_catalog_item(r: sqlite3.Row) -> CatalogItem:
    keys = r.keys()
    return CatalogItem(
        id=r["id"], task_id=r["task_id"], item_key=r["item_key"], title=r["title"],
        url=r["url"], fields=json.loads(r["fields"] or "{}"), status=r["status"],
        owner_status=r["owner_status"] if "owner_status" in keys else "",
        owner_notes=r["owner_notes"] if "owner_notes" in keys else "",
        last_run_id=r["last_run_id"] if "last_run_id" in keys else "",
        first_seen=r["first_seen"], last_seen=r["last_seen"],
        created_at=r["created_at"], updated_at=r["updated_at"],
    )


def list_catalog_items(db_path: Path, task_id: int, status: Optional[str] = None,
                       limit: Optional[int] = None) -> list[CatalogItem]:
    """Catalog rows for a task, most-recently-seen first — optionally scoped to a
    status ('active' | 'gone')."""
    q = "SELECT * FROM catalog_items WHERE task_id=?"
    params: list = [task_id]
    if status:
        q += " AND status=?"
        params.append(status)
    q += " ORDER BY last_seen DESC, id DESC"
    if limit is not None:
        q += " LIMIT ?"
        params.append(limit)
    with cursor(db_path) as cur:
        return [_row_to_catalog_item(r) for r in cur.execute(q, tuple(params)).fetchall()]


def count_catalog_items(db_path: Path, task_id: int, status: Optional[str] = None) -> int:
    q = "SELECT COUNT(*) AS n FROM catalog_items WHERE task_id=?"
    params: list = [task_id]
    if status:
        q += " AND status=?"
        params.append(status)
    with cursor(db_path) as cur:
        return cur.execute(q, tuple(params)).fetchone()["n"]


def get_catalog_item(db_path: Path, item_id: int) -> Optional[CatalogItem]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM catalog_items WHERE id=?", (item_id,)).fetchone()
        return _row_to_catalog_item(r) if r else None


def get_catalog_item_by_key(db_path: Path, task_id: int, item_key: str) -> Optional[CatalogItem]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM catalog_items WHERE task_id=? AND item_key=?",
                        (task_id, item_key)).fetchone()
        return _row_to_catalog_item(r) if r else None


def upsert_catalog_item(db_path: Path, item: CatalogItem) -> None:
    """Insert a new catalog row, or refresh an existing one for (task_id, item_key).

    On conflict ONLY the agent-observed columns + last_seen/status/run are updated —
    `first_seen` is preserved and the owner-set columns (owner_status, owner_notes)
    are deliberately NEVER in the DO UPDATE clause, so a run can never clobber the
    owner's annotations."""
    now = now_utc()
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO catalog_items(task_id, item_key, title, url, fields, status,
                    owner_status, owner_notes, last_run_id, first_seen, last_seen,
                    created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(task_id, item_key) DO UPDATE SET
                    title=excluded.title, url=excluded.url, fields=excluded.fields,
                    status=excluded.status, last_run_id=excluded.last_run_id,
                    last_seen=excluded.last_seen, updated_at=excluded.updated_at""",
            (item.task_id, item.item_key, item.title, item.url, json.dumps(item.fields),
             item.status, item.owner_status, item.owner_notes, item.last_run_id,
             item.first_seen, item.last_seen, now, now),
        )


def mark_catalog_gone(db_path: Path, task_id: int, present_keys) -> int:
    """Mark every currently-active catalog row for this task whose key is NOT in
    `present_keys` as status='gone' (kept, not deleted). Returns rows changed."""
    present = set(present_keys or [])
    now = now_utc()
    with cursor(db_path) as cur:
        rows = cur.execute(
            "SELECT item_key FROM catalog_items WHERE task_id=? AND status='active'",
            (task_id,)).fetchall()
        gone = [r["item_key"] for r in rows if r["item_key"] not in present]
        for key in gone:
            cur.execute(
                "UPDATE catalog_items SET status='gone', updated_at=? "
                "WHERE task_id=? AND item_key=?",
                (now, task_id, key))
        return len(gone)


def set_catalog_owner(db_path: Path, item_id: int, owner_status: Optional[str] = None,
                      owner_notes: Optional[str] = None) -> None:
    """Owner edit of a catalog row's status/notes. Only the fields explicitly passed
    are changed; the agent-observed columns are left untouched."""
    sets: list[str] = []
    params: list = []
    if owner_status is not None:
        sets.append("owner_status=?")
        params.append(owner_status)
    if owner_notes is not None:
        sets.append("owner_notes=?")
        params.append(owner_notes)
    if not sets:
        return
    sets.append("updated_at=?")
    params.append(now_utc())
    params.append(item_id)
    with cursor(db_path) as cur:
        cur.execute(f"UPDATE catalog_items SET {', '.join(sets)} WHERE id=?", tuple(params))


def prune_catalog(db_path: Path, task_id: int, retention_days: int) -> int:
    """Retention for the catalog: delete rows that are `gone` AND un-annotated (no
    owner_status / owner_notes) AND haven't been seen in more than `retention_days`
    days. Currently-active rows and ANY row the owner annotated are always kept —
    your application history is never pruned. retention_days<=0 keeps everything.
    Returns how many rows were deleted."""
    if retention_days <= 0:
        return 0
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    with cursor(db_path) as cur:
        cur.execute(
            """DELETE FROM catalog_items
               WHERE task_id=? AND status='gone'
                 AND owner_status='' AND owner_notes='' AND last_seen < ?""",
            (task_id, cutoff))
        return cur.rowcount


# ---------------------------------------------------------------------- assets
def _row_to_asset(r: sqlite3.Row) -> Asset:
    keys = r.keys()
    return Asset(id=r["id"], name=r["name"], kind=r["kind"], content=r["content"],
                 content_type=(r["content_type"] if "content_type" in keys else "text/plain"),
                 blob=(r["blob"] if "blob" in keys else ""),
                 meta=json.loads(r["meta"] or "{}"),
                 created_at=r["created_at"], updated_at=r["updated_at"])


def upsert_asset(db_path: Path, asset: Asset) -> None:
    now = now_utc()
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO assets(name, kind, content, content_type, blob, meta, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                    kind=excluded.kind, content=excluded.content,
                    content_type=excluded.content_type, blob=excluded.blob, meta=excluded.meta,
                    updated_at=excluded.updated_at""",
            (asset.name, asset.kind, asset.content, asset.content_type, asset.blob,
             json.dumps(asset.meta), now, now),
        )


def get_asset(db_path: Path, name: str) -> Optional[Asset]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM assets WHERE name=?", (name,)).fetchone()
        return _row_to_asset(r) if r else None


def list_assets(db_path: Path) -> list[Asset]:
    with cursor(db_path) as cur:
        return [_row_to_asset(r) for r in cur.execute("SELECT * FROM assets ORDER BY name").fetchall()]


def delete_asset(db_path: Path, name: str) -> None:
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM assets WHERE name=?", (name,))
        cur.execute("DELETE FROM task_assets WHERE asset_name=?", (name,))


def set_task_assets(db_path: Path, task_id: int, names: list[str]) -> None:
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM task_assets WHERE task_id=?", (task_id,))
        for name in names:
            if name:
                cur.execute("INSERT OR IGNORE INTO task_assets(task_id, asset_name) VALUES(?,?)",
                            (task_id, name))


def list_task_assets(db_path: Path, task_id: int) -> list[str]:
    with cursor(db_path) as cur:
        rows = cur.execute("SELECT asset_name FROM task_assets WHERE task_id=? ORDER BY asset_name",
                           (task_id,)).fetchall()
        return [r["asset_name"] for r in rows]


# ---------------------------------------------------------------- deliverables
def _row_to_deliverable(r: sqlite3.Row) -> Deliverable:
    keys = r.keys()
    return Deliverable(
        id=r["id"], task_id=r["task_id"], run_id=r["run_id"], name=r["name"],
        content=r["content"],
        content_type=(r["content_type"] if "content_type" in keys else "text/plain"),
        blob=(r["blob"] if "blob" in keys else ""),
        delivered=bool(r["delivered"]), created_at=r["created_at"])


def create_deliverable(db_path: Path, d: Deliverable) -> int:
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO deliverables(task_id, run_id, name, content, content_type, blob,
                                        delivered, created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (d.task_id, d.run_id, d.name, d.content, d.content_type, d.blob,
             int(d.delivered), d.created_at),
        )
        return cur.lastrowid


def list_deliverables(db_path: Path, task_id: int, limit: int = 50) -> list[Deliverable]:
    with cursor(db_path) as cur:
        rows = cur.execute(
            "SELECT * FROM deliverables WHERE task_id=? ORDER BY created_at DESC LIMIT ?",
            (task_id, limit)).fetchall()
        return [_row_to_deliverable(r) for r in rows]


def prune_deliverables(db_path: Path, task_id: int, keep: int) -> list[str]:
    """Keep only the newest ``keep`` deliverables for a task; delete older rows.

    ``keep <= 0`` disables pruning (keep everything). Returns the ``run_id``s that
    remain, so callers can tidy any matching on-disk copies."""
    with cursor(db_path) as cur:
        if keep > 0:
            cur.execute(
                """DELETE FROM deliverables
                    WHERE task_id=? AND id NOT IN (
                        SELECT id FROM deliverables WHERE task_id=?
                        ORDER BY created_at DESC, id DESC LIMIT ?
                    )""",
                (task_id, task_id, keep))
        rows = cur.execute(
            "SELECT DISTINCT run_id FROM deliverables WHERE task_id=?", (task_id,)
        ).fetchall()
        return [r["run_id"] for r in rows]


def get_deliverable(db_path: Path, deliverable_id: int) -> Optional[Deliverable]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM deliverables WHERE id=?", (deliverable_id,)).fetchone()
        return _row_to_deliverable(r) if r else None


def mark_deliverable_delivered(db_path: Path, deliverable_id: int) -> None:
    with cursor(db_path) as cur:
        cur.execute("UPDATE deliverables SET delivered=1 WHERE id=?", (deliverable_id,))


# ------------------------------------------------------------------ chat
def add_chat_message(db_path: Path, msg: ChatMessage) -> int:
    with cursor(db_path) as cur:
        cur.execute(
            "INSERT INTO chat_messages(task_id, role, content, created_at) VALUES(?,?,?,?)",
            (msg.task_id, msg.role, msg.content, msg.created_at),
        )
        return cur.lastrowid


def list_chat_messages(db_path: Path, task_id: int, limit: int = 200) -> list[ChatMessage]:
    # Return the most RECENT `limit` messages, in chronological (oldest→newest)
    # order. Taking the oldest N instead would, past the cap, drop recent turns and
    # break chat.send's `[:-1]` (which assumes the just-added message is included).
    with cursor(db_path) as cur:
        rows = cur.execute(
            "SELECT * FROM (SELECT * FROM chat_messages WHERE task_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT ?) ORDER BY created_at ASC, id ASC",
            (task_id, limit)).fetchall()
        return [ChatMessage(id=r["id"], task_id=r["task_id"], role=r["role"],
                            content=r["content"], created_at=r["created_at"]) for r in rows]


def clear_chat(db_path: Path, task_id: int) -> None:
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM chat_messages WHERE task_id=?", (task_id,))


# ------------------------------------------------------------------ MCP servers
def _row_to_mcp(r: sqlite3.Row) -> McpServer:
    return McpServer(
        id=r["id"], name=r["name"], url=r["url"], mode=r["mode"],
        enabled=bool(r["enabled"]), auth_kind=r["auth_kind"],
        auth=json.loads(r["auth"] or "{}"), tools=json.loads(r["tools"] or "[]"),
        created_at=r["created_at"], updated_at=r["updated_at"],
    )


def upsert_mcp_server(db_path: Path, s: McpServer) -> None:
    now = now_utc()
    with cursor(db_path) as cur:
        cur.execute(
            """INSERT INTO mcp_servers(name, url, mode, enabled, auth_kind, auth, tools,
                                       created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                   url=excluded.url, mode=excluded.mode, enabled=excluded.enabled,
                   auth_kind=excluded.auth_kind, auth=excluded.auth, tools=excluded.tools,
                   updated_at=excluded.updated_at""",
            (s.name, s.url, s.mode, int(s.enabled), s.auth_kind,
             json.dumps(s.auth), json.dumps(s.tools), now, now),
        )


def get_mcp_server(db_path: Path, name: str) -> Optional[McpServer]:
    with cursor(db_path) as cur:
        r = cur.execute("SELECT * FROM mcp_servers WHERE name=?", (name,)).fetchone()
        return _row_to_mcp(r) if r else None


def list_mcp_servers(db_path: Path, enabled_only: bool = False) -> list[McpServer]:
    q = "SELECT * FROM mcp_servers"
    if enabled_only:
        q += " WHERE enabled=1"
    q += " ORDER BY name"
    with cursor(db_path) as cur:
        return [_row_to_mcp(r) for r in cur.execute(q).fetchall()]


def delete_mcp_server(db_path: Path, name: str) -> None:
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM mcp_servers WHERE name=?", (name,))
        cur.execute("DELETE FROM task_mcp_servers WHERE server_name=?", (name,))


def set_mcp_tools(db_path: Path, name: str, tools: list) -> None:
    with cursor(db_path) as cur:
        cur.execute("UPDATE mcp_servers SET tools=?, updated_at=? WHERE name=?",
                    (json.dumps(tools), now_utc(), name))


def set_task_mcp_servers(db_path: Path, task_id: int, names: list[str]) -> None:
    with cursor(db_path) as cur:
        cur.execute("DELETE FROM task_mcp_servers WHERE task_id=?", (task_id,))
        for n in names:
            if n:
                cur.execute("INSERT OR IGNORE INTO task_mcp_servers(task_id, server_name) VALUES(?,?)",
                            (task_id, n))


def list_task_mcp_servers(db_path: Path, task_id: int) -> list[str]:
    with cursor(db_path) as cur:
        rows = cur.execute("SELECT server_name FROM task_mcp_servers WHERE task_id=? ORDER BY server_name",
                           (task_id,)).fetchall()
        return [r["server_name"] for r in rows]

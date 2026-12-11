"""Understudy — domain types.

Plain dataclasses and enums shared across the codebase. These mirror the SQLite
schema in `db.py` but stay storage-agnostic so they're easy to test and reason
about. Keep them boring: no I/O, no side effects.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional


def now_utc() -> str:
    """ISO-8601 UTC timestamp — the one time format used everywhere in storage."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TaskMode(str, enum.Enum):
    """What a task is allowed to do. Read-only tasks may look; write tasks act."""

    READ = "read"
    WRITE = "write"


class RunStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    OK = "ok"              # completed; may or may not have new findings
    NO_CHANGE = "no_change"  # completed; nothing new since last time
    BLOCKED = "blocked"    # refused by the safety gate
    ERROR = "error"        # the agent or harness failed
    NEEDS_LOGIN = "needs_login"  # detected logged-out; a human must re-seed
    COULD_NOT_CHECK = "could_not_check"  # site down / page wouldn't load; state kept, retry next run


class SessionState(str, enum.Enum):
    HEALTHY = "healthy"
    LOGGED_OUT = "logged_out"
    UNKNOWN = "unknown"


class ProposalStatus(str, enum.Enum):
    """Lifecycle of a self-proposed prompt change. It waits for you."""

    PENDING = "pending"    # the task proposed it; awaiting your accept/decline
    ACCEPTED = "accepted"  # you accepted; applied as a new author='self' version
    DECLINED = "declined"  # you declined; recorded, never applied


@dataclass
class Task:
    """A recurring job. Managed from the dashboard, persisted to the DB.

    ``capabilities`` names what the task needs (e.g. ``web``, ``slack_read``).
    ``mode`` is READ or WRITE; WRITE tasks are refused while Understudy runs in
    read-only mode (the default). See `safety.py`.
    """

    name: str
    prompt: str
    schedule: str  # cron expression, 5-field (min hour dom mon dow)
    mode: TaskMode = TaskMode.READ
    capabilities: list[str] = field(default_factory=lambda: ["web"])
    enabled: bool = True
    # Self-adaptation: may this task PROPOSE an improved prompt at runtime?
    # Off by default; also gated globally. Proposals are never auto-applied.
    allow_self_edits: bool = False
    # Per-task daily cap on proposals; None inherits the global default
    # (Settings.max_prompt_rewrites_per_day).
    max_self_edits_per_day: Optional[int] = None
    # Optional Gmail plus-address tag for the "Send Private Emails" connector: the
    # documents this task delivers go to <base-local>+<private_email_tag>@<base-domain>
    # (e.g. user+jobs@example.com), always a variant of the ONE configured address —
    # never a third party. Empty = the plain base address. Set by the owner, never by
    # the agent. (Plain run notifications are NOT tagged — they go to the base address,
    # like a Slack ping.)
    private_email_tag: str = ""
    # Whether THIS task emails, independent of the global "Send email notifications"
    # switch: 'inherit' (follow the global toggle), 'always' (email even when the
    # global switch is off, as long as SMTP is configured), 'never' (stay silent even
    # when the global switch is on). Email always goes only to your own address.
    email_mode: str = "inherit"   # inherit | always | never
    # Whether this task's routine CHANGE/deliverable pings go to Slack: 'inherit'
    # (default — Slack them when Slack is configured) or 'never' (mute the routine
    # pings; email still gets them). Error/needs-login alerts and action approvals are
    # NOT affected — Slack stays the "something needs you" channel regardless.
    slack_mode: str = "inherit"   # inherit | never
    # "Send Private Emails" connector: when on, this task may DELIVER documents it
    # produces to the owner by emitting an `emails` array (subject/body/attachments),
    # sent by the app to the owner's own address — tagged with `private_email_tag`
    # when set — never a third party. Read-only-safe (send-to-self). Off by default.
    allow_private_email: bool = False
    # Optional: field names (from each observation's `attributes`) to journal over time.
    # Empty = no history (the default; change detection is unaffected either way). When
    # set, every run appends a row per field whose value changed, so drift is queryable
    # later. Consequence-free — this feeds history only, never the alert decision. The
    # names are also handed to the agent so it reliably reports them each run.
    tracked_fields: list[str] = field(default_factory=list)
    # Persistent catalog (opt-in "tracked collection"). When on, the app keeps a
    # deduplicated, DURABLE record of every item the agent reports — one row per
    # distinct item, with first/last-seen and an active|gone status. Items that drop
    # off (no longer reported) are KEPT and marked gone, not pruned like the live
    # ledger, so the full set of everything ever seen stays browsable. `catalog_identity`
    # names the fields (from `tracked_fields`, plus "title") that identify a unique item
    # — the app builds a DETERMINISTIC dedupe key from their normalized values, so the
    # same item collapses to one row across runs regardless of the agent's wording (it
    # falls back to the agent's own key only if identity is unset or a field is missing).
    # Reuses `tracked_fields` for which attributes to capture. Owner-set status/notes on
    # a catalog row are never touched by a run. Pure sidecar — never affects change
    # detection or alerts.
    catalog: bool = False
    catalog_identity: list[str] = field(default_factory=list)
    # Per-task wall-clock budget for the agent subprocess, in seconds. None inherits
    # the global default (Settings.agent_timeout_s). Raise it for heavy tasks (e.g. a
    # multi-search job hunt that reads many full listings) whose honest work exceeds the
    # global cap and would otherwise be killed mid-run.
    agent_timeout_s: Optional[int] = None
    id: Optional[int] = None
    prompt_version: int = 1
    created_at: str = field(default_factory=now_utc)
    updated_at: str = field(default_factory=now_utc)


@dataclass
class PromptVersion:
    """An append-only record of a task's prompt over time (the 'palimpsest').

    Nothing here is ever overwritten. Each change records the new text, a diff,
    the reason, and who made it (you or Understudy itself).
    """

    task_id: int
    version: int
    prompt: str
    reason: str = "initial"
    author: str = "human"  # "human" | "self"
    diff: str = ""
    id: Optional[int] = None
    created_at: str = field(default_factory=now_utc)


@dataclass
class PromptProposal:
    """A prompt improvement a task proposed for itself during a run.

    It is stored PENDING and never applied until you accept it — accepting
    records it as a new ``author='self'`` `PromptVersion`. Declining keeps the
    record for the audit trail without changing the task.
    """

    task_id: int
    run_id: str
    proposed_prompt: str
    reason: str = ""
    status: ProposalStatus = ProposalStatus.PENDING
    id: Optional[int] = None
    created_at: str = field(default_factory=now_utc)
    decided_at: str = ""


class PendingActionStatus(str, enum.Enum):
    """Lifecycle of a write action awaiting the owner's approval (confirm-before-
    irreversible). A plan run proposes it with NO write tools; nothing happens until
    the owner Accepts, which authorizes a scoped execute run."""

    PENDING = "pending"    # a plan run proposed it; awaiting Accept/Decline
    APPROVED = "approved"  # owner accepted; authorized for a scoped execute run
    DECLINED = "declined"  # owner declined; never executed
    DONE = "done"          # an execute run carried it out
    FAILED = "failed"      # an execute run tried and failed


@dataclass
class PendingAction:
    """A state-changing action a write task WANTS to take. Stored by a plan run (which
    holds no write tools); the app asks the owner to Accept/Decline, and only an approved
    action is carried out by a follow-up execute run. See docs/DECISION-write-capabilities.md."""

    task_id: int
    run_id: str
    capability: str
    description: str            # owner-facing: what it wants to do
    detail: str = ""           # human-readable exact parameters
    # Structured, machine-usable params for an APP-MEDIATED action the app performs on
    # approval (e.g. email_send: {"to","subject","body"}; slack_write: {"channel","text"}).
    # Empty for agent-mediated actions (calendar/sql/web) that the agent carries out itself.
    params: dict = field(default_factory=dict)
    irreversible: bool = True
    status: PendingActionStatus = PendingActionStatus.PENDING
    id: Optional[int] = None
    created_at: str = field(default_factory=now_utc)
    decided_at: str = ""


@dataclass
class Run:
    """One execution of a task."""

    task_id: int
    run_id: str  # short unique id, also used in logs
    status: RunStatus = RunStatus.PENDING
    started_at: str = field(default_factory=now_utc)
    finished_at: str = ""
    duration_s: float = 0.0
    summary: str = ""          # short, human-facing result
    detail: str = ""           # full agent transcript / stdout (for the log view)
    new_findings: int = 0
    cost_usd: float = 0.0
    error: str = ""
    id: Optional[int] = None
    # Token usage + main model from the agent result — telemetry only, NOT persisted
    # (no DB column; a run loaded from the DB has these empty).
    tokens: dict = field(default_factory=dict)
    model: str = ""


@dataclass
class Finding:
    """Something the agent surfaced on a run — a listing, a message, a post.

    ``key`` is a stable identity for dedupe (e.g. an item id or a URL);
    ``fingerprint`` is a hash of the content used to detect changes.
    """

    task_id: int
    run_id: str
    key: str
    title: str
    body: str = ""
    url: str = ""
    fingerprint: str = ""
    id: Optional[int] = None
    created_at: str = field(default_factory=now_utc)


@dataclass
class Observation:
    """One item in a task's ledger — the durable state-of-record for a watch."""

    task_id: int
    item_key: str
    title: str = ""
    url: str = ""
    attributes: dict = field(default_factory=dict)
    fingerprint: str = ""
    status: str = "active"  # active | removed
    # Consecutive runs this active item has been unseen. The ledger only reports an
    # item "gone" once this crosses a confirmation threshold, so a single partial or
    # truncated snapshot can't fire a false burst of removals. Reset to 0 whenever
    # the item is seen again.
    miss_count: int = 0
    id: Optional[int] = None
    first_seen: str = field(default_factory=now_utc)
    last_seen: str = field(default_factory=now_utc)
    updated_at: str = field(default_factory=now_utc)


@dataclass
class FieldHistory:
    """One journaled value of a tracked field — the append-on-change record behind
    'has this drifted over time?'. Written only on a successful observation run and
    only when the value actually changed (or on first sight), so it stays a clean
    time series rather than a per-run dump. Purely a sidecar: it never influences
    change detection or the notify decision."""

    task_id: int
    item_key: str
    field: str
    value: str = ""
    run_id: str = ""
    id: Optional[int] = None
    observed_at: str = field(default_factory=now_utc)


@dataclass
class CatalogItem:
    """One row in a task's persistent catalog (opt-in "tracked collection").

    Unlike an `Observation` (the live watch set, pruned when the agent stops
    reporting it), a catalog item is DURABLE: once seen it is kept, marked `gone`
    when it stops being reported rather than deleted, so the full history of
    everything ever seen stays browsable and dedupe survives across runs. `fields`
    is the agent-observed attribute dict (source, company, title, salary, …).
    `owner_status` and `owner_notes` are set by the owner in the dashboard and are
    NEVER overwritten by a run. Pure sidecar — never affects change detection or
    the notify decision. See `catalog.py`.
    """

    task_id: int
    item_key: str
    title: str = ""
    url: str = ""
    fields: dict = field(default_factory=dict)
    status: str = "active"          # active | gone
    owner_status: str = ""          # owner-set (e.g. applied | interviewing | rejected)
    owner_notes: str = ""           # owner-set free text
    last_run_id: str = ""
    id: Optional[int] = None
    first_seen: str = field(default_factory=now_utc)
    last_seen: str = field(default_factory=now_utc)
    created_at: str = field(default_factory=now_utc)
    updated_at: str = field(default_factory=now_utc)


@dataclass
class Asset:
    """A reference document/dataset the agent can use (resume, catalog). Not secret.

    ``content`` is always the TEXT the agent sees — for an uploaded binary (docx/pdf/
    xlsx) that's the extracted text. ``blob`` holds base64 of the original bytes for
    binaries (empty for text assets), so the file can be downloaded back verbatim.
    """

    name: str
    content: str = ""
    kind: str = "document"  # document | dataset | text
    content_type: str = "text/plain"  # mime of the original upload
    blob: str = ""                    # base64 of original bytes (binary uploads only)
    meta: dict = field(default_factory=dict)
    id: Optional[int] = None
    created_at: str = field(default_factory=now_utc)
    updated_at: str = field(default_factory=now_utc)

    @property
    def is_binary(self) -> bool:
        return bool(self.blob)


@dataclass
class Deliverable:
    """A document the agent produced during a run (e.g. a tailored resume).

    Text deliverables live in ``content``. Rendered binary files (xlsx/pdf/docx)
    keep base64 bytes in ``blob`` with the mime in ``content_type`` (``content`` empty).
    """

    task_id: int
    run_id: str
    name: str
    content: str = ""
    content_type: str = "text/plain"
    blob: str = ""                    # base64 of bytes for binary (xlsx/pdf/docx)
    delivered: bool = False
    id: Optional[int] = None
    created_at: str = field(default_factory=now_utc)

    @property
    def is_binary(self) -> bool:
        return bool(self.blob)


@dataclass
class ChatMessage:
    task_id: int
    role: str  # user | assistant
    content: str
    id: Optional[int] = None
    created_at: str = field(default_factory=now_utc)


@dataclass
class McpServer:
    """A remote MCP server the agent can use (e.g. Memory Vault, Mealie).

    `mode` is the per-server read/write toggle YOU choose: a `read` server's tools
    are always available to a bound task (you've judged its writes harmless); a
    `write` server's tools are gated behind read/write mode + the task's write mode.
    Non-secret auth config lives in `auth`; the secret (app-password / bearer
    token) lives in the vault under ``mcp:<name>``.
    """

    name: str
    url: str
    mode: str = "write"          # 'read' | 'write' (write = gated, the safe default)
    enabled: bool = True
    auth_kind: str = "none"      # none | bearer | m2m | oauth2 (interactive)
    # Non-secret auth config. m2m: token_endpoint, client_id, username, scope.
    # oauth2: authorize_endpoint, token_endpoint, client_id, scope (+ optional
    # authorize_params). The client_secret + captured refresh_token live in the vault.
    auth: dict = field(default_factory=dict)
    tools: list = field(default_factory=list)  # cached tool names (display only)
    id: Optional[int] = None
    created_at: str = field(default_factory=now_utc)
    updated_at: str = field(default_factory=now_utc)

    @property
    def is_write(self) -> bool:
        return self.mode == "write"


@dataclass
class SessionHealth:
    """Login/session state for one site, driving the 're-login needed' alert."""

    site: str
    state: SessionState = SessionState.UNKNOWN
    last_ok: str = ""
    last_checked: str = field(default_factory=now_utc)
    note: str = ""
    id: Optional[int] = None

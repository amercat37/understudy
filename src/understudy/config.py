"""Understudy — configuration.

All runtime configuration comes from environment variables (loaded from a
`.env` file in local dev via python-dotenv; injected by docker-compose in
production). Nothing here reads secrets from disk except the `.env` file, and
no secret ever leaves this module except into the process it configures.

Design invariants
-----------------
* **Secrets live only in the environment.** They are never written to the
  database, never rendered into a prompt, and never logged (see
  `logging_setup.RedactionFilter`). `Settings.redact()` is the one helper that
  turns a secret into a safe display string.
* **Read-only by default.** `SAFETY_MODE` defaults to ``read_only``. Flipping it
  to ``read_write`` is a deliberate, documented act (see docs/SECURITY.md).
* **Localhost-only dashboard.** The web UI binds to 127.0.0.1 by default; the
  compose file publishes it to the loopback interface only. Reach it over an
  SSH tunnel, never the open internet.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:  # optional in prod (env is injected), required-ish in local dev
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover - dotenv is a convenience only
    pass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int, minimum: "int | None" = None) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        val = int(raw) if raw else default
    except ValueError:
        val = default
    # Clamp only when a floor is given (durations/intervals): a parseable negative
    # would otherwise make every run time out instantly or tighten the reload loop.
    # Counts like post_max_per_window keep 0 as a meaningful "disabled" value.
    if minimum is not None:
        val = max(minimum, val)
    return val


_TRUE = ("1", "true", "yes", "on")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return default if raw == "" else raw in _TRUE


def _env_optbool(name: str) -> Optional[bool]:
    """Tri-state: None when unset, else the parsed boolean."""
    raw = os.environ.get(name, "").strip().lower()
    return None if raw == "" else raw in _TRUE


# Tokens are matched by these prefixes for redaction. Add new prefixes here as
# you add credential types so logs stay clean by construction.
SECRET_PREFIXES = ("sk-ant-", "xoxb-", "xapp-", "xoxp-", "ghp_", "github_pat_")


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the environment. Build once with `Settings.load()`."""

    # --- storage ---------------------------------------------------------
    data_dir: Path = Path("data")
    db_path: Path = Path("data/understudy.db")
    logs_dir: Path = Path("logs")
    profile_dir: Path = Path("data/browser-profile")  # persistent Chromium profile
    tasks_dir: Path = Path("data/tasks")  # per-task working folders (assets, deliverables, memory)

    # --- safety ----------------------------------------------------------
    # "read_only" (default) or "read_write". Read-only refuses to run any task
    # that declares write capabilities and restricts the agent's tool surface.
    safety_mode: str = "read_only"
    # Self-adaptation (a task proposing an improved prompt at runtime). Off by
    # default and gated globally here + per task; changes are proposed, never
    # auto-applied. `max_prompt_rewrites_per_day` is the inherited daily default.
    self_edits_enabled: bool = False
    max_prompt_rewrites_per_day: int = 3
    # Deliverable retention: keep only the newest N produced files per task (older
    # ones are pruned each run so the DB + on-disk copies stay bounded). 0 = keep all.
    deliverable_retention_per_task: int = 50
    # Field-history retention: keep only the newest N journaled values per (item,
    # tracked field), pruned each run so a fast-changing field can't grow unbounded.
    # 0 = keep all.
    field_history_keep_per_field: int = 200
    # Catalog retention: days after which a GONE, un-annotated catalog row is pruned
    # (active rows and any owner-annotated row are always kept). 0 = keep forever.
    catalog_retention_days: int = 90

    # --- the reasoning brain (Claude Code on your subscription) ----------
    claude_bin: str = "claude"
    claude_oauth_token: str = ""  # CLAUDE_CODE_OAUTH_TOKEN — subscription auth
    claude_model: str = ""  # empty = Claude Code's default
    agent_timeout_s: int = 900  # long-horizon browser work can take minutes

    # --- observability (OpenTelemetry) -----------------------------------
    # When set (e.g. "http://otel-collector:4318"), Understudy exports a span per
    # run to the collector AND enables Claude Code's own telemetry so a hung run's
    # last action is captured. Empty (default) = telemetry fully off / no-op.
    otel_endpoint: str = ""
    otel_service_name: str = "understudy"
    suggest_timeout_s: int = 120  # the prompt coach is a quick text-only call
    mcp_config: Path = Path(".mcp.json")

    # --- agent privilege drop (defense-in-depth) --------------------------
    # The task-run agent browses UNTRUSTED web pages. When agent_uid > 0 (and the app
    # is root) the `claude -p` subprocess is run as that non-root uid, with the vault
    # key + DB locked to root, so a prompt-injected agent cannot read them. 0 = no drop
    # (the historical behaviour; kept for tests and non-container use). See
    # docs/SECURITY-agent-isolation.md.
    agent_uid: int = 0
    agent_gid: int = 0                        # 0 → mirror agent_uid
    agent_home: Path = Path("/home/pwuser")   # writable HOME for the dropped agent (Claude Code + npm caches)
    agent_work_base: Path = Path("agent-work")  # per-run scratch cwd base (agent-owned; catches Playwright artifacts)

    # --- browser isolation / cookie sealing (phase 2a) --------------------
    # When browser_uid > 0 (and the app is root), the Playwright browser runs as a DIFFERENT
    # non-root uid than the agent, as a per-run SSE server the agent connects to over
    # localhost. The profile is chmod-700 to the browser uid, so the agent (a different uid)
    # cannot read the cookie files — it drives the browser but can't exfiltrate the session.
    # 0 = OFF (the agent spawns Playwright over stdio as itself; the historical behaviour).
    # See docs/DESIGN-phase2-sandbox.md §2a.
    browser_uid: int = 0
    browser_gid: int = 0                       # 0 → mirror browser_uid
    browser_home: Path = Path("/home/browser")
    browser_mcp_port: int = 8931

    # --- Slack (notifications) ------------------------------------------
    slack_bot_token: str = ""  # xoxb-… (chat:write, files:write)
    slack_app_token: str = ""  # xapp-… (connections:write, Socket Mode — Phase 3)
    slack_channel: str = ""  # e.g. C0BLS0C2V97 (#understudy)

    # --- Email-to-self (a notify channel locked to YOUR address; read-only-safe) -
    email_enabled: bool = False
    email_to: str = ""          # the ONLY destination — your own address
    email_smtp_host: str = "smtp.gmail.com"
    email_smtp_port: int = 587
    email_smtp_user: str = ""   # Gmail address; app password in the vault or EMAIL_PASSWORD
    email_password: str = ""    # .env fallback for the app password (vault value wins)
    email_from: str = ""        # defaults to the SMTP user if blank

    # --- dashboard -------------------------------------------------------
    web_host: str = "127.0.0.1"  # localhost-only; do NOT expose publicly
    web_port: int = 8765
    # Where an OAuth provider redirects the browser back after consent (for the
    # interactive "Connect" flow that authorizes a public MCP server). It must match
    # BOTH the redirect URI you register with the provider AND how you actually reach
    # the dashboard — e.g. your SSH-tunnel local address. Defaults to the loopback
    # dashboard address; set OAUTH_REDIRECT_BASE if your tunnel uses a different port.
    oauth_redirect_base: str = ""
    scripts_dir: Path = Path("scripts")  # where login.sh lives (mounted at /app/scripts)
    # The cross-process run lock. It only coordinates the container's own processes
    # (scheduler + dashboard), so it must sit on a filesystem where `flock` works —
    # NOT a bind-mounted volume (flock is a no-op on some Docker/virtiofs mounts).
    # In Docker we point it at /tmp via UNDERSTUDY_RUN_LOCK; locally data/ is fine.
    run_lock_path: Path = Path("data/run.lock")

    # --- reverse proxy / web security ------------------------------------
    # Turn these on when a proxy (Traefik/nginx/Caddy, optionally behind
    # Cloudflare) terminates HTTPS in front of the app. `behind_proxy` is the
    # master switch: it enables ProxyFix (trust X-Forwarded-*), defaults secure
    # cookies on, and makes rate-limiting/logging key on the real client IP.
    behind_proxy: bool = False
    # How many proxy hops to trust for X-Forwarded-* (Traefik alone = 1;
    # Cloudflare -> Traefik = 2). Getting this right is a SECURITY requirement:
    # trusting too many hops lets a client spoof its IP and bypass rate limits.
    proxy_hops: int = 1
    # Explicit override for the Secure cookie flag. None => follow `behind_proxy`.
    # IMPORTANT: Secure cookies are NOT sent over plain http, so leave this off
    # (or unset) for local http testing, or you can never stay logged in.
    session_cookie_secure: Optional[bool] = None
    csrf_enabled: bool = True
    rate_limit_enabled: bool = True
    login_max_attempts: int = 10     # failed logins per window before lockout
    login_window_s: int = 300        # the window those failures are counted in
    login_lockout_s: int = 900       # how long a locked-out IP stays locked
    post_max_per_window: int = 240   # global per-IP POST cap (0 disables)
    post_window_s: int = 60

    # --- vault -----------------------------------------------------------
    # The vault master key. If UNDERSTUDY_SECRET_KEY is set in the env, it is
    # used (strongest: key lives off the data volume). Otherwise a key is
    # generated on first run and stored at `secret_key_file` (zero-setup; key
    # sits with the data). Either way, the key never lives in the database.
    secret_key: str = ""
    secret_key_file: Path = Path("data/.secret.key")

    # --- misc ------------------------------------------------------------
    timezone: str = "America/New_York"
    log_level: str = "INFO"
    # How often the scheduler re-syncs its jobs to the DB, so tasks added/edited/
    # deleted in the dashboard start (or stop) firing without a process restart.
    scheduler_reload_s: int = 60

    # populated in __post_init__-style loader; kept for introspection
    _raw_present: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def load(cls) -> "Settings":
        data_dir = Path(_env("UNDERSTUDY_DATA_DIR", "data"))
        logs_dir = Path(_env("UNDERSTUDY_LOGS_DIR", "logs"))
        return cls(
            data_dir=data_dir,
            db_path=Path(_env("UNDERSTUDY_DB", str(data_dir / "understudy.db"))),
            logs_dir=logs_dir,
            profile_dir=Path(_env("UNDERSTUDY_PROFILE_DIR", str(data_dir / "browser-profile"))),
            tasks_dir=Path(_env("UNDERSTUDY_TASKS_DIR", str(data_dir / "tasks"))),
            safety_mode=_env("SAFETY_MODE", "read_only").lower(),
            self_edits_enabled=_env("SELF_EDITS_ENABLED", "").lower() in ("1", "true", "yes", "on"),
            max_prompt_rewrites_per_day=_env_int("MAX_PROMPT_REWRITES_PER_DAY", 3),
            deliverable_retention_per_task=_env_int("DELIVERABLE_RETENTION_PER_TASK", 50),
            field_history_keep_per_field=_env_int("FIELD_HISTORY_KEEP_PER_FIELD", 200),
            catalog_retention_days=_env_int("CATALOG_RETENTION_DAYS", 90),
            claude_bin=_env("CLAUDE_BIN", "claude"),
            claude_oauth_token=_env("CLAUDE_CODE_OAUTH_TOKEN"),
            claude_model=_env("CLAUDE_MODEL"),
            agent_timeout_s=_env_int("AGENT_TIMEOUT_S", 900, minimum=1),
            otel_endpoint=_env("UNDERSTUDY_OTEL_ENDPOINT", ""),
            otel_service_name=_env("UNDERSTUDY_OTEL_SERVICE", "understudy"),
            suggest_timeout_s=_env_int("SUGGEST_TIMEOUT_S", 120, minimum=1),
            mcp_config=Path(_env("MCP_CONFIG", ".mcp.json")),
            agent_uid=_env_int("UNDERSTUDY_AGENT_UID", 0, minimum=0),
            agent_gid=_env_int("UNDERSTUDY_AGENT_GID", 0, minimum=0),
            agent_home=Path(_env("UNDERSTUDY_AGENT_HOME", "/home/pwuser")),
            agent_work_base=Path(_env("UNDERSTUDY_AGENT_WORK", "agent-work")),
            browser_uid=_env_int("UNDERSTUDY_BROWSER_UID", 0, minimum=0),
            browser_gid=_env_int("UNDERSTUDY_BROWSER_GID", 0, minimum=0),
            browser_home=Path(_env("UNDERSTUDY_BROWSER_HOME", "/home/browser")),
            browser_mcp_port=_env_int("UNDERSTUDY_BROWSER_MCP_PORT", 8931, minimum=1),
            slack_bot_token=_env("SLACK_BOT_TOKEN"),
            slack_app_token=_env("SLACK_APP_TOKEN"),
            slack_channel=_env("SLACK_CHANNEL"),
            email_enabled=_env_bool("EMAIL_ENABLED", False),
            email_to=_env("EMAIL_TO"),
            email_smtp_host=_env("EMAIL_SMTP_HOST", "smtp.gmail.com"),
            email_smtp_port=_env_int("EMAIL_SMTP_PORT", 587),
            email_smtp_user=_env("EMAIL_SMTP_USER"),
            email_password=_env("EMAIL_PASSWORD"),
            email_from=_env("EMAIL_FROM"),
            scripts_dir=Path(_env("UNDERSTUDY_SCRIPTS_DIR", "scripts")),
            run_lock_path=Path(_env("UNDERSTUDY_RUN_LOCK", str(data_dir / "run.lock"))),
            secret_key=_env("UNDERSTUDY_SECRET_KEY"),
            secret_key_file=Path(_env("UNDERSTUDY_SECRET_KEY_FILE", str(data_dir / ".secret.key"))),
            web_host=_env("WEB_HOST", "127.0.0.1"),
            web_port=_env_int("WEB_PORT", 8765),
            oauth_redirect_base=_env("OAUTH_REDIRECT_BASE", ""),
            behind_proxy=_env_bool("UNDERSTUDY_BEHIND_PROXY", False),
            proxy_hops=_env_int("UNDERSTUDY_PROXY_HOPS", 1),
            session_cookie_secure=_env_optbool("SESSION_COOKIE_SECURE"),
            csrf_enabled=_env_bool("CSRF_ENABLED", True),
            rate_limit_enabled=_env_bool("RATE_LIMIT_ENABLED", True),
            login_max_attempts=_env_int("LOGIN_MAX_ATTEMPTS", 10),
            login_window_s=_env_int("LOGIN_WINDOW_S", 300, minimum=1),
            login_lockout_s=_env_int("LOGIN_LOCKOUT_S", 900, minimum=1),
            post_max_per_window=_env_int("POST_MAX_PER_WINDOW", 240),
            post_window_s=_env_int("POST_WINDOW_S", 60, minimum=1),
            timezone=_env("TZ", "America/New_York"),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
            scheduler_reload_s=_env_int("SCHEDULER_RELOAD_S", 60, minimum=1),
        )

    # --- helpers ---------------------------------------------------------
    @property
    def read_only(self) -> bool:
        return self.safety_mode != "read_write"

    @property
    def drop_privileges(self) -> bool:
        """Should the task-run agent subprocess be run as a non-root uid?"""
        return self.agent_uid > 0

    @property
    def effective_agent_gid(self) -> int:
        """The gid for the dropped agent — explicit agent_gid, else mirror the uid."""
        return self.agent_gid or self.agent_uid

    @property
    def isolate_browser(self) -> bool:
        """Should the Playwright browser run as a separate uid (cookie sealing)?"""
        return self.browser_uid > 0

    @property
    def effective_browser_gid(self) -> int:
        return self.browser_gid or self.browser_uid

    def cookie_secure(self) -> bool:
        """Effective Secure-cookie flag: explicit override, else follow behind_proxy."""
        if self.session_cookie_secure is None:
            return self.behind_proxy
        return self.session_cookie_secure

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.logs_dir, self.profile_dir, self.db_path.parent):
            p.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def redact(value: str) -> str:
        """Turn a secret into a safe, recognizable-but-useless display string."""
        if not value:
            return "(unset)"
        for prefix in SECRET_PREFIXES:
            if value.startswith(prefix):
                return f"{prefix}…{value[-4:]}"
        if len(value) <= 8:
            return "…"
        return f"{value[:3]}…{value[-3:]}"

    def slack_configured(self) -> bool:
        return bool(self.slack_bot_token and self.slack_channel)

    def claude_configured(self) -> bool:
        return bool(self.claude_oauth_token)

    def oauth_redirect_uri(self) -> str:
        """The absolute redirect URI for the interactive MCP OAuth flow — must exactly
        match the URI registered with the provider (and be reachable by your browser).
        The container binds 0.0.0.0, so default the redirect to loopback (what a tunneled
        browser actually uses); override with OAUTH_REDIRECT_BASE if your tunnel differs."""
        if self.oauth_redirect_base:
            base = self.oauth_redirect_base.rstrip("/")
        else:
            host = "127.0.0.1" if self.web_host in ("0.0.0.0", "", "::") else self.web_host
            base = f"http://{host}:{self.web_port}"
        return base + "/oauth/callback"

    def status(self) -> dict:
        """Non-secret health snapshot, safe to render on the dashboard/logs."""
        return {
            "safety_mode": self.safety_mode,
            "read_only": self.read_only,
            "db_path": str(self.db_path),
            "profile_dir": str(self.profile_dir),
            "timezone": self.timezone,
            "claude_token": self.redact(self.claude_oauth_token),
            "claude_configured": self.claude_configured(),
            "slack_bot_token": self.redact(self.slack_bot_token),
            "slack_app_token": self.redact(self.slack_app_token),
            "slack_channel": self.slack_channel or "(unset)",
            "slack_configured": self.slack_configured(),
            "web": f"{self.web_host}:{self.web_port}",
        }

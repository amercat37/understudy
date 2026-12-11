"""Understudy — the reasoning brain (Claude Code, headless, on your subscription).

We shell out to the Claude Code CLI in print mode (``claude -p``). Claude Code
does the thinking and drives the browser via the Playwright MCP server; we hand
it the task prompt, a read-only tool allowlist, and the MCP config, and read
back a single JSON object it prints at the end of its turn.

Why a subprocess and not the API: the whole project runs on your flat Claude
subscription (no metered API), and the CLI's ``setup-token`` OAuth is the only
auth path that honors that. We deliberately do **not** use ``--bare`` mode,
which ignores the subscription token.

The subprocess call is injected (``run_cli``) so tests can drive this module
with a fake CLI and never spawn a real process.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

# Cap on a single collected output file (documents capability). Big enough for any resume /
# report / deck, small enough that a runaway can't blow up the DB.
MAX_OUTPUT_BYTES = 25 * 1024 * 1024

from .config import Settings
from .logging_setup import get_logger
from .models import Task
from .safety import allowed_tools, system_preamble

log = get_logger("agent")

# A run_cli takes (argv, env, timeout) — plus optional keyword drop-privilege args
# (cwd/user/group) that only the real CLI honours — and returns (rc, stdout, stderr).
# Test fakes keep the 3-positional-arg form; the extra kwargs are passed ONLY when the
# agent runs privilege-dropped (agent_uid>0), which never happens under the test fixtures.
RunCli = Callable[..., "tuple[int, str, str]"]


@dataclass
class AgentResult:
    # The agent's own judgment of the run (hybrid Model B — the app no longer
    # diffs; the agent compares the live page to what it reported last time):
    #   "changes" | "no_change" | "could_not_check" | "needs_login" | "error"
    status: str
    summary: str = ""
    # Human-readable change lines the agent produced (New/Gone/Changed …). This is
    # what goes to Slack/email — the agent's judgment, not an app-computed diff.
    changes: list = field(default_factory=list)         # list[str]
    raw: str = ""          # full transcript for the log view
    cost_usd: float = 0.0
    error: str = ""
    note: str = ""         # why it could_not_check, if applicable
    # Optional self-improvement the agent proposed for its own prompt. Only
    # populated when the task invited it; the runner gates whether it's stored.
    proposal_prompt: str = ""
    proposal_reason: str = ""
    # The full current set the agent observed. The app PERSISTS this as the task's
    # memory (fed back next run) and shows it on the task page — it does NOT diff
    # it. None when the agent reported no set (e.g. could_not_check / error).
    state: Optional[list] = None                        # list[dict] | None
    deliverables: list = field(default_factory=list)   # list[{"name","content"}]
    # Files the agent wrote to ./out/ in the compute sandbox this run (documents capability).
    # list[{"name": str, "data": bytes, "is_binary": bool}] — the runner saves them as
    # deliverables. Collected from the workspace, not the agent's JSON, so they're real files.
    produced_files: list = field(default_factory=list)
    # Private emails the agent asked to deliver to the OWNER (only sent when the
    # task has the "Send Private Emails" connector enabled; the app sends them,
    # locked to the owner's own address). list[{subject,body,tag,attachments}]
    emails: list = field(default_factory=list)
    # Per-site login state the agent observed this run: [{"domain","state"}] where
    # state is "authenticated" | "needs_login". Drives per-domain session health so a
    # multi-site task can mark each login independently. Empty when none reported.
    logins: list = field(default_factory=list)
    # Token usage for this run, summed across every model the CLI used (the main model
    # plus any helper calls), from its JSON wrapper: keys input / output / cache_read /
    # cache_write. Empty when the CLI reported none (timeout, non-JSON output, older CLI).
    # Telemetry only — never persisted, never affects the run.
    tokens: dict = field(default_factory=dict)
    model: str = ""        # the model that did most of the work (highest cost), if known
    # Write actions the agent WANTS to take but must not perform unattended (the
    # confirm-before-irreversible flow). On a plan run the agent has no write tools, so
    # it describes each intended action here instead of doing it; the app stores them
    # pending, asks the owner to Accept/Decline, and only then runs an execute pass.
    # list[{"capability","description","detail","irreversible"}]
    pending_actions: list = field(default_factory=list)


def _default_run_cli(argv: list[str], env: dict, timeout: int, *,
                     cwd: "str | None" = None, user: "int | None" = None,
                     group: "int | None" = None) -> "tuple[int, str, str]":
    # start_new_session=True puts claude and everything it spawns (the Playwright
    # MCP server, Chromium on the shared browser profile) in their own process
    # group. On timeout, subprocess.run would SIGKILL only the direct `claude`
    # child, orphaning the Chromium tree — which keeps holding the profile's
    # SingletonLock and can break the *next* scheduled run. So we manage the
    # process ourselves and group-kill the whole tree on timeout.
    #
    # cwd/user/group are set ONLY on a privilege-dropped run (agent_uid>0): the child
    # setuids to a non-root user (that can't read the vault key/DB) and runs in an
    # agent-owned scratch cwd. extra_groups=[] drops root's supplementary groups.
    extra: dict = {}
    if cwd is not None:
        extra["cwd"] = cwd
    if user is not None:
        extra["user"] = user
        extra["group"] = group if group is not None else user
        extra["extra_groups"] = []
    proc = subprocess.Popen(
        argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True, **extra,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)  # whole tree, incl. Chromium
        except (ProcessLookupError, PermissionError):  # pragma: no cover - already gone
            proc.kill()
        out, err = proc.communicate()  # reap (no zombie) AND recover the partial output
        # Re-raise WITH the partial output attached so the caller can log a breadcrumb
        # (the last thing the agent did before it stalled), instead of a blank timeout.
        raise subprocess.TimeoutExpired(argv, timeout, output=out, stderr=err)


def _make_agent_workspace(settings: Settings) -> Path:
    """Create a fresh, agent-owned scratch directory to use as the run's cwd.

    The Playwright MCP writes snapshot/screenshot artifacts to the process cwd; before
    this they littered /app (root-owned, and a root cwd the dropped agent can't write).
    A per-run dir under the agent-owned work base keeps them contained, writable by the
    dropped agent, and cleaned up after the run. Also the seed of the future doc-workspace.
    """
    base = settings.agent_work_base
    base.mkdir(parents=True, exist_ok=True)
    ws = Path(tempfile.mkdtemp(prefix="run-", dir=str(base)))
    os.chown(ws, settings.agent_uid, settings.effective_agent_gid)
    return ws


def _stage_inputs(workspace: Path, stage_files: Optional[list], settings: Settings) -> None:
    """Set up the compute workspace's ./in and ./out dirs and drop the bound input files
    (e.g. a .docx resume) into ./in, so the sandbox can read them and write results to ./out.
    Everything is chowned to the agent uid so the dropped agent + sidecar can use it."""
    in_dir, out_dir = workspace / "in", workspace / "out"
    in_dir.mkdir(exist_ok=True)
    out_dir.mkdir(exist_ok=True)
    for f in stage_files or []:
        name = os.path.basename(str(f.get("name", ""))) or "input"
        (in_dir / name).write_bytes(f.get("data", b""))
    if settings.drop_privileges:
        for p in [in_dir, out_dir, *in_dir.iterdir(), *out_dir.iterdir()]:
            try:
                os.chown(p, settings.agent_uid, settings.effective_agent_gid)
            except OSError:  # pragma: no cover - best effort
                pass


def _collect_outputs(workspace: Path) -> list:
    """Read every file the sandbox wrote to ./out as a produced deliverable."""
    out_dir = workspace / "out"
    produced: list = []
    if not out_dir.is_dir():
        return produced
    for p in sorted(out_dir.iterdir()):
        if not p.is_file() or p.stat().st_size > MAX_OUTPUT_BYTES:
            continue
        data = p.read_bytes()
        try:
            data.decode("utf-8")
            is_binary = False
        except UnicodeDecodeError:
            is_binary = True
        produced.append({"name": p.name, "data": data, "is_binary": is_binary})
    return produced


def _privilege_drop(settings: Settings) -> "tuple[dict, Optional[Path]]":
    """Return (popen_extra, workspace) for a run.

    When configured to drop privileges AND we are actually root (only root can setuid),
    make an agent-owned workspace and the Popen kwargs to run the child as the non-root
    agent. Otherwise return ({}, None) so the run is byte-for-byte the old root behaviour
    — which is what every unit test and any non-root/dev host gets.
    """
    if not settings.drop_privileges or os.geteuid() != 0:
        return {}, None
    ws = _make_agent_workspace(settings)
    extra = {"cwd": str(ws), "user": settings.agent_uid, "group": settings.effective_agent_gid}
    return extra, ws


def build_prompt(settings: Settings, task: Task, extra_context: str = "",
                 execute: bool = False) -> str:
    parts = [system_preamble(settings, task, execute)]
    if extra_context:
        parts.append(extra_context)
    parts.append(task.prompt)
    return "\n".join(parts)


def build_argv(settings: Settings, task: Task, extra_context: str = "",
               mcp_config_path=None, extra_allowed_tools=None,
               execute: bool = False) -> list[str]:
    tools = allowed_tools(settings, task, execute) + list(extra_allowed_tools or [])
    # `--permission-mode acceptEdits` (below) auto-approves file-edit tools even when
    # they are NOT in --allowedTools — which would let a read task write files (it did:
    # a read run created /app/testout.txt). --disallowedTools is an explicit deny that
    # overrides that auto-accept, so it is the REAL guard for writes. Deny the
    # filesystem/shell tools Understudy never hands out, but respect the rare case where
    # a capability legitimately put one in the allowlist.
    never_grant = ["Write", "Edit", "MultiEdit", "NotebookEdit", "Bash"]
    disallowed = [t for t in never_grant if t not in tools]
    argv = [
        settings.claude_bin,
        "-p",
        build_prompt(settings, task, extra_context, execute),
        "--output-format",
        "json",
        "--permission-mode",
        "acceptEdits",  # non-interactive; --allowedTools + --disallowedTools are the guard
        "--allowedTools",
        ",".join(tools),
    ]
    if disallowed:
        argv += ["--disallowedTools", ",".join(disallowed)]
    # A per-run MCP config (base browser + bound servers) overrides the base one.
    # Pass it as an ABSOLUTE path: the agent runs privilege-dropped in its own scratch
    # cwd, so a relative config (the default settings.mcp_config = ".mcp.json") would
    # resolve against that cwd and not be found — claude exits 1 before any work. Resolve
    # here (relative to the app's cwd) so the child gets a cwd-independent path.
    cfg = mcp_config_path if mcp_config_path is not None else settings.mcp_config
    if cfg and Path(str(cfg)).exists():
        argv += ["--mcp-config", str(Path(str(cfg)).resolve())]
    if settings.claude_model:
        argv += ["--model", settings.claude_model]
    return argv


def _parse_agent_json(result_text: str) -> Optional[dict]:
    """Extract the agent's JSON result — the whole string if it's pure JSON, else
    the JSON object embedded in surrounding prose. Uses a real JSON scanner
    (`raw_decode` from each ``{``), so a ``}`` inside a string value can't confuse
    it, and picks the object that extends furthest (the outer result, not a nested
    ``attributes`` dict)."""
    text = result_text.strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # The result JSON is always at the tail; scanning every '{' is O(n·parse), so
    # on pathologically large non-JSON text only scan the tail (bounds the cost).
    if len(text) > 500_000:
        text = text[-500_000:]
    decoder = json.JSONDecoder()
    best, best_end = None, -1
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and end > best_end:
            best, best_end = obj, end
    return best


_USAGE_KEYS = (  # our name, modelUsage (camelCase) name, usage (snake_case) name
    ("input", "inputTokens", "input_tokens"),
    ("output", "outputTokens", "output_tokens"),
    ("cache_read", "cacheReadInputTokens", "cache_read_input_tokens"),
    ("cache_write", "cacheCreationInputTokens", "cache_creation_input_tokens"),
)


def _int(v) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def parse_usage(outer) -> tuple[dict, str]:
    """Token counts + main model from the CLI's JSON wrapper. Pure; never raises.

    Prefers ``modelUsage`` (per-model totals that include helper-model calls and match
    ``total_cost_usd``); falls back to the top-level ``usage`` block. Returns ({}, "")
    when neither is usable."""
    try:
        if not isinstance(outer, dict):
            return {}, ""
        mu = outer.get("modelUsage")
        if isinstance(mu, dict) and mu:
            tokens = {k: 0 for k, _, _ in _USAGE_KEYS}
            model, best = "", -1.0
            for name, m in mu.items():
                if not isinstance(m, dict):
                    continue
                for k, camel, _ in _USAGE_KEYS:
                    tokens[k] += _int(m.get(camel))
                try:
                    c = float(m.get("costUSD") or 0)
                except (TypeError, ValueError):
                    c = 0.0
                if c > best:
                    model, best = str(name), c
            return tokens, model
        u = outer.get("usage")
        if isinstance(u, dict) and u:
            return {k: _int(u.get(snake)) for k, _, snake in _USAGE_KEYS}, ""
    except Exception:  # pragma: no cover - defensive; usage is best-effort
        pass
    return {}, ""


def parse_result(returncode: int, stdout: str, stderr: str) -> AgentResult:
    """Turn raw CLI output into an `AgentResult`. Pure and fully testable."""
    if returncode != 0 and not stdout.strip():
        return AgentResult(status="error", raw=stderr or stdout,
                           error=f"claude exited {returncode}: {stderr.strip()[:400]}")

    # Claude Code --output-format json wraps the answer: {"result": "...", "total_cost_usd": ...}
    result_text = stdout
    cost = 0.0
    tokens: dict = {}
    model = ""
    try:
        outer = json.loads(stdout)
        if isinstance(outer, dict) and "result" in outer:
            result_text = str(outer.get("result", ""))
            cost = float(outer.get("total_cost_usd", 0) or 0)
            tokens, model = parse_usage(outer)
    except json.JSONDecodeError:
        pass  # not JSON-wrapped; treat stdout as the raw transcript

    payload = _parse_agent_json(result_text)
    if payload is None:
        # The agent didn't emit our JSON tail. Keep the transcript for the log
        # view and surface it as an error so it's visible, not silently dropped.
        return AgentResult(
            status="error",
            summary=result_text.strip()[:300],
            raw=result_text,
            cost_usd=cost,
            error="agent did not return the expected JSON result object",
            tokens=tokens,
            model=model,
        )

    # `outcome` is the Model-B field; fall back to legacy `status` for tolerance.
    status = str(payload.get("outcome") or payload.get("status") or "no_change").lower()
    # `changes` must be a LIST of lines. A real model sometimes emits a bare string
    # (or a number) — only iterate a genuine list, else drop it, so a malformed
    # value can't become garbage char-by-char lines or crash the run.
    raw_changes = payload.get("changes")
    changes = ([str(c).strip() for c in raw_changes if str(c).strip()]
               if isinstance(raw_changes, list) else [])
    prop = payload.get("prompt_proposal") or {}
    if not isinstance(prop, dict):
        prop = {}
    # The full current set the agent saw. None when it reported no set at all
    # (could_not_check / error) — distinct from [] ("I looked and see nothing").
    raw_state = payload.get("state")
    if raw_state is None:
        raw_state = payload.get("items")  # tolerate the old key name
    state = [i for i in raw_state if isinstance(i, dict)] if isinstance(raw_state, list) else None
    deliverables = [
        {"name": str(d.get("name", "")).strip(), "content": str(d.get("content", ""))}
        for d in (payload.get("deliverables") or [])
        if isinstance(d, dict) and str(d.get("name", "")).strip() and str(d.get("content", "")).strip()
    ]
    # Private emails to deliver to the owner. Only iterate a genuine list; coerce and
    # bound each field so a malformed value can't crash the run.
    raw_emails = payload.get("emails")
    emails = []
    if isinstance(raw_emails, list):
        for e in raw_emails:
            if not isinstance(e, dict):
                continue
            atts = []
            for a in (e.get("attachments") or []):
                if not isinstance(a, dict):
                    continue
                nm = str(a.get("name", "")).strip()
                if not nm:
                    continue
                # keep the typed fields so the app can render xlsx/pdf/docx (not just text)
                att = {"name": nm}
                if a.get("content") is not None:
                    att["content"] = str(a.get("content", ""))
                if a.get("format"):
                    att["format"] = str(a.get("format", "")).strip().lower()
                if a.get("markdown") is not None:
                    att["markdown"] = str(a.get("markdown", ""))
                if isinstance(a.get("rows"), list):
                    att["rows"] = a["rows"]
                if isinstance(a.get("slides"), list):
                    att["slides"] = a["slides"]
                # attach a file the sandbox wrote to ./out verbatim (preserves real
                # Word formatting); "convert":"pdf" renders it to a faithful PDF.
                if a.get("file"):
                    att["file"] = str(a.get("file", "")).strip()
                if a.get("convert"):
                    att["convert"] = str(a.get("convert", "")).strip().lower()
                atts.append(att)
            # Note: the recipient tag is NOT taken from the agent — the app routes every
            # delivery to the owner's own address (optionally +task.private_email_tag).
            emails.append({
                "subject": str(e.get("subject", "")).strip(),
                "body": str(e.get("body", "")),
                "attachments": atts,
            })
    # Per-site login state: [{"domain","state"}]. Only iterate a genuine list and
    # keep well-formed entries (a real domain + a known state) so imperfect model
    # output can't crash the run or write junk session-health rows.
    raw_logins = payload.get("logins")
    logins = []
    if isinstance(raw_logins, list):
        for item in raw_logins:
            if not isinstance(item, dict):
                continue
            domain = str(item.get("domain", "")).strip()
            # NB: use a distinct name — `state` above holds the observed item set and
            # must NOT be clobbered here, or the task's persisted memory becomes a bare
            # login-state string on any run that reports both items and a login.
            login_state = str(item.get("state", "")).strip().lower()
            if domain and login_state in ("authenticated", "needs_login"):
                logins.append({"domain": domain, "state": login_state})
    # Write actions to confirm before running (confirm-before-irreversible). Tolerant:
    # only a genuine list of dicts, each coerced/bounded so imperfect output can't crash.
    pending_actions = []
    for pa in (payload.get("pending_actions") or []):
        if not isinstance(pa, dict):
            continue
        desc = str(pa.get("description", "")).strip()
        if not desc:
            continue
        # Structured params for an app-mediated action. Models are inconsistent about where
        # they put them — accept `params`, or `detail` as an object, or `detail` as a
        # JSON-string object. Whatever we can lift into a dict becomes params; a plain-text
        # detail stays detail.
        raw_detail = pa.get("detail")
        params = pa.get("params") if isinstance(pa.get("params"), dict) else {}
        detail = ""
        if params:
            detail = "" if isinstance(raw_detail, dict) else str(raw_detail or "").strip()
        elif isinstance(raw_detail, dict):
            params = raw_detail
        elif isinstance(raw_detail, str):
            s = raw_detail.strip()
            if s.startswith("{"):
                try:
                    p = json.loads(s)
                    if isinstance(p, dict):
                        params = p
                except json.JSONDecodeError:
                    pass
            if not params:
                detail = s  # plain-text detail
        pending_actions.append({
            "capability": str(pa.get("capability", "")).strip(),
            "description": desc,
            "detail": detail,
            "params": params,
            "irreversible": bool(pa.get("irreversible", True)),
        })
    return AgentResult(
        status=status,
        summary=str(payload.get("summary", "")).strip(),
        changes=changes,
        raw=result_text,
        cost_usd=cost,
        tokens=tokens,
        model=model,
        note=str(payload.get("note", "")).strip(),
        proposal_prompt=str(prop.get("prompt", "")).strip(),
        proposal_reason=str(prop.get("reason", "")).strip(),
        state=state,
        deliverables=deliverables,
        emails=emails,
        logins=logins,
        pending_actions=pending_actions,
    )


def run_agent(settings: Settings, task: Task, env: dict, run_cli: RunCli = _default_run_cli,
              extra_context: str = "", mcp_config_path=None, extra_allowed_tools=None,
              execute: bool = False, stage_files: Optional[list] = None,
              collect_outputs: bool = False) -> AgentResult:
    """Execute one task with the agent and return a parsed result.

    stage_files/collect_outputs drive the document sandbox (phase 2b): staged inputs are
    written to the run workspace's ./in, and files the sandbox wrote to ./out are collected
    into result.produced_files. Both require a workspace (privilege-drop), so they are no-ops
    outside the container."""
    argv = build_argv(settings, task, extra_context, mcp_config_path, extra_allowed_tools, execute)
    log.info("invoking agent for task=%s pass=%s tools=%d mcp=%s",
             task.name, "execute" if execute else "plan",
             len(allowed_tools(settings, task, execute)) + len(extra_allowed_tools or []),
             extra_allowed_tools or "-")
    popen_extra, workspace = _privilege_drop(settings)
    if workspace is not None:
        log.info("agent privilege drop task=%s uid=%d cwd=%s",
                 task.name, settings.agent_uid, workspace)
        if stage_files or collect_outputs:
            _stage_inputs(workspace, stage_files, settings)
    produced: list = []
    # Per-task budget wins over the global default; None (the common case) inherits it.
    timeout_s = task.agent_timeout_s or settings.agent_timeout_s
    try:
        rc, out, err = run_cli(argv, env, timeout_s, **popen_extra)
    except subprocess.TimeoutExpired as exc:
        # Capture the agent's last output before the kill so a timed-out run leaves a
        # breadcrumb (which search/site it was on) instead of a blank error.
        partial = (exc.output or "") if isinstance(getattr(exc, "output", None), str) else ""
        tail = partial.strip()[-300:]
        log.error("agent timed out after %ss for task=%s%s", timeout_s, task.name,
                  (" last-output=%r" % tail if tail else ""))
        err_msg = f"timeout after {timeout_s}s"
        if tail:
            err_msg += f" (last output: …{tail})"
        return AgentResult(status="error", error=err_msg)
    except FileNotFoundError:
        return AgentResult(status="error",
                           error=f"claude binary not found: {settings.claude_bin!r}")
    finally:
        if workspace is not None:
            if collect_outputs:
                produced = _collect_outputs(workspace)
            shutil.rmtree(workspace, ignore_errors=True)
    result = parse_result(rc, out, err)
    result.produced_files = produced
    # On any non-clean status (could_not_check / needs_login / error) log WHY, so a
    # pasted log is self-diagnosing. Prefer the field meant for the reason: note
    # (why it couldn't check) → error → summary. Clean runs stay uncluttered.
    detail = ""
    if result.status not in ("changes", "no_change"):
        reason = (result.note or result.error or result.summary).strip()
        if reason:
            detail = " detail=%r" % reason[:200]
    t = result.tokens
    tok = (" tokens=in:%d out:%d cache_read:%d cache_write:%d" % (
        t.get("input", 0), t.get("output", 0), t.get("cache_read", 0), t.get("cache_write", 0))
        if t else "")
    log.info("agent finished task=%s status=%s changes=%d state=%s produced=%d cost=$%.4f%s%s",
             task.name, result.status, len(result.changes),
             "-" if result.state is None else len(result.state), len(produced),
             result.cost_usd, tok, detail)
    return result


def agent_env(settings: Settings, base_env: dict) -> dict:
    """Build the child environment: pass the subscription token through, and
    make sure no metered API key sneaks in (which would bill you)."""
    from . import resolve
    env = dict(base_env)
    token = resolve.claude_token(settings)  # vault value if set, else env
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    # Belt and suspenders: never let an API key be used instead of the subscription.
    env.pop("ANTHROPIC_API_KEY", None)
    if settings.drop_privileges:
        # The child setuids to a non-root user, so root's HOME (/root) is unwritable to
        # it — Claude Code, npx (@playwright/mcp), and node all need a writable HOME for
        # their caches/config. Point them at the agent's own home.
        home = str(settings.agent_home)
        env["HOME"] = home
        env["USER"] = env["LOGNAME"] = "pwuser"
        env["XDG_CACHE_HOME"] = f"{home}/.cache"
        env["XDG_CONFIG_HOME"] = f"{home}/.config"
        env["npm_config_cache"] = f"{home}/.npm"
    # Observability: when an OTel endpoint is configured, turn on Claude Code's own
    # telemetry so the agent's tool calls / API requests stream to the collector — the
    # timestamped event trail whose last entry pinpoints a hung run. No-op otherwise.
    otel = (getattr(settings, "otel_endpoint", "") or "").strip()
    if otel:
        env["CLAUDE_CODE_ENABLE_TELEMETRY"] = "1"
        env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otel   # e.g. http://otel-collector:4318
        env["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"  # Claude Code's Node exporter needs HTTP, not gRPC
        env["OTEL_METRICS_EXPORTER"] = "otlp"
        env["OTEL_LOGS_EXPORTER"] = "otlp"
        env["OTEL_SERVICE_NAME"] = f"{getattr(settings, 'otel_service_name', 'understudy')}-agent"
        # Privacy: do NOT include user-prompt content in the exported events (the
        # collector also redacts, but keep it out at the source too).
        env["OTEL_LOG_USER_PROMPTS"] = "0"
        # Flush promptly so a run that stalls has already exported its last events.
        env["OTEL_METRIC_EXPORT_INTERVAL"] = "10000"
        env["OTEL_LOGS_EXPORT_INTERVAL"] = "5000"
    return env

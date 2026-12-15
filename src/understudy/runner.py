"""Understudy — the run orchestrator.

`run_task` is the heart of the loop: it takes one task and carries it all the
way through — safety gate, agent, dedupe, storage, session health, Slack — and
returns the persisted `Run`. Everything it touches is injected (the CLI runner
and the Slack client) so the whole pipeline is unit-testable without a browser,
a subprocess, or the network.

Each run is bracketed by RUN START / RUN END log banners carrying the run_id, so
one run can be grepped out of an interleaved log and pasted for debugging.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import mimetypes
import os
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import agent as agent_mod
from . import appconfig, catalog, db, ledger, mcp_runtime, notify, render, resolve, sessions, telemetry
from .config import Settings
from .email_notify import make_email
from .logging_setup import bind_run, get_logger, unbind_run
from .models import (
    Deliverable,
    PendingAction,
    PendingActionStatus,
    PromptProposal,
    Run,
    RunStatus,
    SessionHealth,
    SessionState,
    Task,
    TaskMode,
    now_utc,
)
from .runlock import run_lock
from .safety import SafetyError, gate_task
from .slack import SlackClient, notify_pending_actions, notify_proposal, notify_run

log = get_logger("runner")


def _new_run_id() -> str:
    return uuid.uuid4().hex[:10]


def create_pending_run(settings: Settings, task: Task) -> Run:
    """Create the run row as PENDING and return it. Used so the dashboard can get a
    run_id to redirect to *before* the (possibly long) work happens in the
    background. The synchronous path calls this then `execute_run` immediately."""
    run = Run(task_id=task.id or 0, run_id=_new_run_id(), status=RunStatus.PENDING)
    db.create_run(settings.db_path, run)
    return run


def run_task(
    settings: Settings,
    task: Task,
    run_cli: agent_mod.RunCli = agent_mod._default_run_cli,
    slack: SlackClient | None = None,
) -> Run:
    """Create and execute a run synchronously (CLI, scheduler, MCP, tests)."""
    run = create_pending_run(settings, task)
    return execute_run(settings, task, run, run_cli=run_cli, slack=slack)


def execute_run(
    settings: Settings,
    task: Task,
    run: Run,
    run_cli: agent_mod.RunCli = agent_mod._default_run_cli,
    slack: SlackClient | None = None,
    run_approved: bool = False,
) -> Run:
    """Carry a pending `run` through the full pipeline. The agent step (the part
    that drives the shared browser) runs under the cross-process run lock, so runs
    never collide — a run waits in PENDING until it holds the lock.

    A write task runs in two passes (confirm-before-irreversible): the default is a
    **plan** pass with NO write tools — the agent proposes state-changing actions, which
    are stored PENDING for the owner to approve. ``run_approved=True`` is an **execute**
    pass: it re-reads the task's APPROVED actions INSIDE the lock (so a double-run finds
    them already settled and no-ops), grants write tools only if any remain, performs them
    in one agent pass, and settles each done/failed by the outcome."""
    token = bind_run(run.run_id)
    started = time.monotonic()
    mcp_path = None
    mcp_temp = False
    changes: list = []
    deliverables: list = []
    private_emails: list = []
    new_pending: list = []
    proposal: PromptProposal | None = None
    notify_status = True  # gate for status alerts (throttled to state transitions)
    login_sites = ""      # domains that newly lapsed this run (named in the alert)
    log.info("RUN START task=%s mode=%s run=%s",
             task.name, task.mode.value, run.run_id)
    # Audit the credential firewall: log which secrets this task is scoped to
    # (names ONLY — values are never decrypted here and never enter the agent's
    # prompt or environment; they're used only at interactive-login time).
    if task.id:
        bound = db.list_task_credentials(settings.db_path, task.id)
        log.info("credential scope task=%s bound=%s", task.name, bound or "(none)")

    try:
        # 1. Safety gate — refuse write tasks in read-only mode (no browser, no lock).
        try:
            gate_task(settings, task)
        except SafetyError as exc:
            run.status = RunStatus.BLOCKED
            run.error = str(exc)
            log.warning("BLOCKED task=%s: %s", task.name, exc)
            # A blocked task is a persistent misconfig — alert once on the transition
            # into 'blocked', not on every scheduled run thereafter.
            notify_status = _prev_terminal_status(settings, task, run.run_id) != RunStatus.BLOCKED
            return _finish(settings, task, run, started, slack, notify_status=notify_status)

        # 2-6. ONE lock spans the browser step AND the state write, so two runs of
        #      the SAME task are fully serialized: the later run can't start its
        #      agent (and so can't overwrite state with a staler snapshot) until the
        #      earlier run has stored its state. Bound assets + the task's LAST
        #      REPORTED STATE (memory) are handed in as read-only context; bound MCP
        #      servers are wired with fresh auth. Notifications (_finish) run OUTSIDE
        #      the lock — no network I/O is ever held under it.
        env = agent_mod.agent_env(settings, dict(os.environ))
        extra = (_asset_context(settings, task) + _memory_context(settings, task)
                 + _catalog_context(settings, task))
        if not run_approved:
            # Plan pass: introspect bound write servers so the agent can propose using them.
            extra += _write_mcp_introspection(settings, task)
        with run_lock(settings):
            run.status = RunStatus.RUNNING
            db.update_run_status(settings.db_path, run.run_id, RunStatus.RUNNING)
            _clear_stale_browser_locks(settings)  # a prior run's browser may have left locks

            # Confirm-before-irreversible: on a "run approved" pass, re-read the task's
            # APPROVED actions INSIDE the lock. A prior queued run may have already settled
            # them (double-click / double-run guard) → empty → this run grants no write
            # tools and is a harmless read-only no-op. Write tools are granted ONLY when
            # there is an approved batch to carry out.
            approved_batch: list = []
            agent_batch: list = []
            app_batch: list = []
            if run_approved:
                approved_batch = db.list_pending_actions(
                    settings.db_path, task_id=task.id or 0,
                    status=PendingActionStatus.APPROVED)
                # Split: the APP performs app-mediated actions (email_send); the AGENT performs
                # the rest (calendar/sql/web via tools) in an execute run.
                app_batch = [a for a in approved_batch if _is_app_mediated(a)]
                agent_batch = [a for a in approved_batch if not _is_app_mediated(a)]
                if agent_batch:
                    extra = extra + _approved_actions_context(agent_batch)
            grant_writes = bool(agent_batch)  # only agent-mediated actions unlock write tools

            # Run the agent for a plan pass, OR when there are agent-mediated actions to carry
            # out. An approved batch of ONLY app-mediated actions (e.g. email) needs no agent.
            # Mint the MCP token INSIDE the lock, right before use, so a short-TTL token can't
            # expire (or the live-token temp file linger) while this run waits for the lock.
            if (not run_approved) or agent_batch:
                mcp_path, mcp_grants, mcp_temp = mcp_runtime.prepare(settings, task, execute=grant_writes)
                # Document sandbox (phase 2b): stage bound files into the run workspace and
                # collect whatever the sandbox produces, when the task holds `documents`.
                docs_cap = "documents" in task.capabilities
                stage_files = _stage_document_inputs(settings, task) if docs_cap else None
                # Cookie sealing (phase 2a): when on, bring up the separate-uid browser SSE
                # server for the run; off → nullcontext, the agent spawns Playwright itself.
                with _browser_ctx(settings):
                    # Stamp the local time HERE (after the lock wait, right before the agent
                    # starts) so a run that queued behind another still gets an accurate clock.
                    result = agent_mod.run_agent(settings, task, env, run_cli=run_cli,
                                                 extra_context=_time_context(settings) + extra,
                                                 mcp_config_path=mcp_path, extra_allowed_tools=mcp_grants,
                                                 execute=grant_writes,
                                                 stage_files=stage_files, collect_outputs=docs_cap)
            else:
                result = agent_mod.AgentResult(status="no_change",
                                               summary="Carrying out approved action(s).")
            run.detail = result.raw
            run.cost_usd = result.cost_usd
            run.tokens = dict(result.tokens)
            run.model = result.model
            run.summary = result.summary

            # 3. Map the agent's OWN judgment (Model B) to a run status. The app does
            #    not diff — the agent already decided what changed. On any run that
            #    couldn't observe (error/needs_login/could_not_check) the stored state
            #    is left untouched, so a failed load never disturbs the memory.
            if result.status == "error":
                run.status = RunStatus.ERROR
                run.error = result.error
                notify_status = _prev_terminal_status(settings, task, run.run_id) != RunStatus.ERROR
            elif result.status == "needs_login":
                run.status = RunStatus.NEEDS_LOGIN
                # Per-domain login health from the agent's report.
                new_logouts = _apply_login_health(settings, result)
                login_sites = ", ".join(new_logouts)
                # Nag only when a login NEWLY lapsed. If the agent named no domains at
                # all, fall back to a coarse transition throttle so a login wall still
                # alerts once.
                if new_logouts:
                    notify_status = True
                elif not result.logins:
                    # No per-domain report at all — fall back to a coarse transition
                    # throttle so a login wall still alerts once.
                    notify_status = _prev_terminal_status(
                        settings, task, run.run_id) != RunStatus.NEEDS_LOGIN
                else:
                    notify_status = False  # reported sites were already logged out
            elif result.status == "could_not_check":
                # Site down / page wouldn't load. Keep last state, retry next run.
                run.status = RunStatus.COULD_NOT_CHECK
                run.error = result.note or result.summary
                notify_status = _prev_terminal_status(settings, task, run.run_id) != RunStatus.COULD_NOT_CHECK
            else:
                # 4. A successful observation. Persist the agent's reported set as the
                #    task's memory (shown on the task page + fed back next run). The
                #    agent's `changes` lines are its judgment → they drive the alert.
                if result.state is not None:
                    # This branch is a SUCCESSFUL observation (could_not_check/error/
                    # needs_login returned earlier), so it is safe to journal tracked
                    # fields — a failed load never reaches here. Journaling is a pure
                    # sidecar; the agent's `changes` still drive the alert.
                    kept = ledger.save_state(
                        settings.db_path, task.id or 0, result.state,
                        tracked_fields=task.tracked_fields, run_id=run.run_id,
                        history_keep=appconfig.field_history_keep_per_field(settings.db_path, settings))
                    log.info("state task=%s: %d item(s) stored, %d change(s) reported",
                             task.name, kept, len(result.changes))
                    # Persistent catalog (opt-in "tracked collection"): upsert the same
                    # reported set into the durable, deduplicated catalog. A pure sidecar,
                    # exactly like the tracked-field journal above — best-effort (a failure
                    # is logged, never raised) and it NEVER touches `changes`, the run
                    # status, or the notify decision.
                    if getattr(task, "catalog", False):
                        try:
                            c_new, c_ref, c_gone = catalog.save_catalog(
                                settings.db_path, task.id or 0, result.state, run_id=run.run_id,
                                identity_fields=task.catalog_identity)
                            # Retention: drop only long-gone, un-annotated rows (never
                            # active or owner-annotated ones). Best-effort like the upsert.
                            pruned = db.prune_catalog(
                                settings.db_path, task.id or 0,
                                appconfig.catalog_retention_days(settings.db_path, settings))
                            log.info("catalog task=%s: %d new, %d refreshed, %d gone, %d pruned",
                                     task.name, c_new, c_ref, c_gone, pruned)
                        except Exception:
                            log.exception("catalog upsert failed task=%s (run unaffected)", task.name)
                changes = list(result.changes)
                run.new_findings = len(changes)

                # 5. Deliverables the agent produced (saved + optionally emailed). A documents
                #    task writes real files to ./out; if the agent ALSO listed one in its JSON
                #    'deliverables', the real file wins — drop the JSON duplicate by name.
                produced_names = {f.get("name") for f in result.produced_files}
                json_deliverables = [d for d in result.deliverables
                                     if d.get("name") not in produced_names]
                deliverables = _save_deliverables(settings, task, run, json_deliverables)
                # 5b. Files the document sandbox wrote to ./out (real bytes, incl. binary).
                if result.produced_files:
                    deliverables = deliverables + _save_produced_files(
                        settings, task, run, result.produced_files)

                # 5b. "Send Private Emails" connector: the agent may deliver documents
                #     to the OWNER. Render each attachment to a real file (xlsx/pdf/docx/
                #     text), archive it as a deliverable (dashboard-viewable), and hand
                #     the prepared emails to _finish (sent outside the lock, locked to the
                #     owner's own address).
                if task.allow_private_email and result.emails:
                    private_emails = _prepare_private_emails(
                        settings, task, run, result.emails,
                        produced_files=result.produced_files)

                # 5c. Retention: keep only the newest N produced files per task so the
                #     DB (blobs included) + on-disk copies stay bounded (0 = keep all).
                _prune_deliverables(settings, task)

                # OK iff there is something to actually show — an `outcome:"changes"`
                # run that lists no change lines has nothing to report, so it is a
                # no-change run (avoids an "OK" run with an empty notification).
                had_activity = bool(changes) or bool(deliverables) or bool(private_emails)
                run.status = RunStatus.OK if had_activity else RunStatus.NO_CHANGE
                # Per-domain login health: mark each site the agent reported (healthy
                # or logged-out) independently. A background site found logged-out on an
                # otherwise-fine run updates the Logins panel; the coarse re-login alert
                # still fires on a `needs_login` outcome.
                bg_logouts = _apply_login_health(settings, result)
                if bg_logouts:
                    log.info("task=%s: login lapsed on %s (run otherwise ok)",
                             task.name, ", ".join(bg_logouts))

                # 6. Self-improvement: store a pending prompt proposal if allowed.
                proposal = _maybe_store_proposal(settings, task, run, result)

            # 7. Confirm-before-irreversible bookkeeping (write tasks). On a "run approved"
            #    pass, settle the whole approved batch by the outcome. On a PLAN pass, store
            #    the write actions the agent proposed as PENDING, awaiting the owner.
            if run_approved:
                # Agent-mediated actions: settled by the run OUTCOME. Success -> DONE. A run
                # that couldn't even ATTEMPT them (site down / login wall) keeps them APPROVED
                # so the owner just clicks "Run approved" again (retryable); a real ERROR ->
                # FAILED (don't auto-retry a possibly-partial write).
                if run.status in (RunStatus.OK, RunStatus.NO_CHANGE):
                    agent_settled = PendingActionStatus.DONE
                elif run.status in (RunStatus.COULD_NOT_CHECK, RunStatus.NEEDS_LOGIN):
                    agent_settled = None
                else:
                    agent_settled = PendingActionStatus.FAILED
                if agent_settled is not None:
                    for a in agent_batch:
                        db.decide_pending_action(settings.db_path, a.id, agent_settled)
                # App-mediated (email_send): the APP performs each and settles by ITS OWN
                # result (allowlist-checked send), and reports it so the owner is notified.
                sent = 0
                for a in app_batch:
                    ok, msg = _perform_email_send(settings, task, a)
                    db.decide_pending_action(settings.db_path, a.id,
                                             PendingActionStatus.DONE if ok else PendingActionStatus.FAILED)
                    changes.append((f"Emailed — {a.description}") if ok
                                   else (f"Email FAILED — {a.description}: {msg}"))
                    sent += 1 if ok else 0
                if app_batch:
                    run.new_findings = len(changes)
                    if sent and run.status == RunStatus.NO_CHANGE:
                        run.status = RunStatus.OK
                    run.summary = (f"Sent {sent}/{len(app_batch)} approved email(s). "
                                   + (run.summary or "")).strip()
                if approved_batch:
                    log.info("run-approved task=%s: %d agent action(s), %d email(s) (%d sent)",
                             task.name, len(agent_batch), len(app_batch), sent)
            elif task.mode == TaskMode.WRITE and result.pending_actions:
                new_pending = _store_pending_actions(settings, task, run, result)

        return _finish(settings, task, run, started, slack, changes=changes, proposal=proposal,
                       deliverables=deliverables, notify_status=notify_status,
                       private_emails=private_emails, login_sites=login_sites,
                       pending_actions=new_pending)

    except Exception as exc:  # never let one task take down the scheduler
        log.exception("unhandled error in run task=%s", task.name)
        run.status = RunStatus.ERROR
        run.error = f"{type(exc).__name__}: {exc}"
        return _finish(settings, task, run, started, slack)
    finally:
        # The per-run MCP config holds live bearer tokens — delete it promptly.
        if mcp_temp and mcp_path:
            try:
                mcp_path.unlink()
            except OSError:
                pass
        unbind_run(token)


def _store_pending_actions(settings: Settings, task: Task, run: Run,
                           result: agent_mod.AgentResult) -> list[PendingAction]:
    """Persist the write actions a PLAN run proposed, as PENDING rows awaiting the owner's
    approval. Nothing is performed — a plan run holds no write tools.

    DEDUPED against still-open actions (pending or approved) by (capability, description):
    a scheduled write task — or a repeat "Run now" — re-proposes the same action every run,
    and we must not pile up duplicate approvals for the owner to wade through."""
    tid = task.id or 0
    open_keys = {(a.capability, a.description) for a in
                 db.list_pending_actions(settings.db_path, task_id=tid, status=PendingActionStatus.PENDING)}
    open_keys |= {(a.capability, a.description) for a in
                  db.list_pending_actions(settings.db_path, task_id=tid, status=PendingActionStatus.APPROVED)}
    created = []
    for pa in result.pending_actions:
        cap, desc = str(pa.get("capability", "")), str(pa.get("description", ""))
        if (cap, desc) in open_keys:
            continue  # already awaiting a decision / a run — don't duplicate
        action = PendingAction(
            task_id=tid, run_id=run.run_id, capability=cap, description=desc,
            detail=str(pa.get("detail", "")),
            params=pa.get("params") if isinstance(pa.get("params"), dict) else {},
            irreversible=bool(pa.get("irreversible", True)),
        )
        action.id = db.create_pending_action(settings.db_path, action)
        open_keys.add((cap, desc))
        created.append(action)
    if created:
        log.info("task=%s: stored %d pending action(s) awaiting approval", task.name, len(created))
    return created


def _write_mcp_introspection(settings: Settings, task: Task) -> str:
    """Plan-pass context: list the bound WRITE MCP servers and their tools so the agent
    KNOWS what's available-behind-approval and can PROPOSE using it — without granting the
    tools (they're withheld on the plan pass). Fixes the case where a natural prompt made
    the agent report could_not_check because it couldn't see a withheld write server."""
    if task.mode != TaskMode.WRITE:
        return ""
    lines = []
    for name in db.list_task_mcp_servers(settings.db_path, task.id or 0):
        s = db.get_mcp_server(settings.db_path, name)
        if s and s.is_write and s.enabled:
            tools = ", ".join(s.tools) if s.tools else "(tools not discovered yet — Test it on the MCP page)"
            lines.append(f"- {s.name}: {tools}")
    if not lines:
        return ""
    return (
        "\n\nAPPROVAL-GATED TOOLS — bound write MCP server(s) you do NOT have on this planning"
        " pass. If the task needs one, do NOT report could_not_check; instead PROPOSE the action"
        " via pending_actions (say what you'd do and with which server/tool). They become usable"
        " only on an approved execute run:\n" + "\n".join(lines) + "\n"
    )


# Capabilities the APP performs directly on approval (the agent never does them). Everything
# else (calendar/sql/web via MCP/browser) is agent-mediated in an execute run.
_APP_MEDIATED_CAPS = {"email_send"}


def _is_app_mediated(action) -> bool:
    return action.capability in _APP_MEDIATED_CAPS


def _perform_email_send(settings: Settings, task: Task, action) -> "tuple[bool, str]":
    """Send an owner-approved email_send action's email — to an ALLOWLISTED recipient ONLY.
    The APP sends it (the agent never has an email tool). Returns (ok, message)."""
    p = action.params or {}
    to = str(p.get("to", "")).strip()
    subject = str(p.get("subject", "")).strip() or "(no subject)"
    body = str(p.get("body", ""))
    if not to:
        return False, "no recipient in the approved action"
    if not appconfig.recipient_allowed(settings.db_path, to):
        log.warning("email_send REFUSED task=%s: %r is not on the allowlist", task.name, to)
        return False, f"{to} is not on the email allowlist — not sent"
    email = dataclasses.replace(make_email(settings), enabled=True)  # capability, not the global toggle
    if not email.configured():
        return False, "email is not configured (Settings → Email)"
    ok = email.send(subject, body, to=to)
    return (ok, f"emailed {to}") if ok else (False, f"SMTP send to {to} failed")


def _approved_actions_context(actions: list) -> str:
    """Context injected on a 'run approved' pass: the exact actions the owner approved.
    The agent is to perform EACH of these and nothing else (execute preamble)."""
    lines = ["\n\nAPPROVED ACTIONS — the owner approved these; perform EACH one and nothing else:"]
    for i, a in enumerate(actions, 1):
        detail = f" — {a.detail}" if a.detail else ""
        cap = f" [{a.capability}]" if a.capability else ""
        lines.append(f"{i}. {a.description}{detail}{cap}")
    return "\n".join(lines) + "\n"


def _pending_actions_message(task: Task, actions: list, escape: bool = True) -> str:
    """A plain notification that a write task planned action(s) awaiting approval. Agent
    text is escaped for Slack (untrusted); email passes through (tokens are inert there)."""
    from .slack import slack_escape
    esc = slack_escape if escape else (lambda s: s)
    lines = [
        f"{len(actions)} action(s) await your approval for task '{esc(task.name)}'.",
        "This write task planned these but did NOT perform them "
        "(it holds no write tools until you approve):",
    ]
    for a in actions[:8]:
        flag = " — IRREVERSIBLE" if a.irreversible else ""
        cap = f" [{esc(a.capability)}]" if a.capability else ""
        lines.append(f"• {esc(a.description)}{cap}{flag}")
    if len(actions) > 8:
        lines.append(f"…and {len(actions) - 8} more.")
    lines.append("Approve or decline on the task's page in the dashboard.")
    return "\n".join(lines)


def _maybe_store_proposal(settings: Settings, task: Task, run: Run,
                          result: agent_mod.AgentResult) -> PromptProposal | None:
    """Store a pending self-proposed prompt change if it's allowed, non-empty,
    actually different, and under today's per-task limit. Never applies it."""
    if not result.proposal_prompt:
        return None
    if not resolve.self_edits_allowed(settings, task):
        # Agent proposed but self-edits are off (global or per-task) — ignore it.
        log.info("ignoring prompt proposal for task=%s (self-edits disabled)", task.name)
        return None
    if result.proposal_prompt.strip() == task.prompt.strip():
        return None  # no-op suggestion
    limit = resolve.self_edit_daily_limit(settings, task)
    used = db.count_proposals_today(settings.db_path, task.id or 0, now_utc()[:10])
    if used >= limit:
        log.info("prompt proposal for task=%s suppressed: daily limit %d reached", task.name, limit)
        return None
    proposal = PromptProposal(
        task_id=task.id or 0, run_id=run.run_id,
        proposed_prompt=result.proposal_prompt, reason=result.proposal_reason,
    )
    proposal.id = db.create_proposal(settings.db_path, proposal)
    log.info("stored PENDING prompt proposal id=%s for task=%s (awaiting your review)",
             proposal.id, task.name)
    return proposal


def _asset_context(settings: Settings, task: Task) -> str:
    """Inline the content of the assets bound to this task as read-only context."""
    if not task.id:
        return ""
    names = db.list_task_assets(settings.db_path, task.id)
    if not names:
        return ""
    blocks = ["REFERENCE MATERIAL (provided for this task — use as needed, read-only):"]
    for name in names:
        a = db.get_asset(settings.db_path, name)
        if a:
            blocks.append(f"--- asset: {a.name} ({a.kind}) ---\n{a.content}")
    context = "\n".join(blocks) + "\n"
    # Assets are re-inlined into the prompt every run (by design — the agent gets
    # fresh context each time). We don't truncate (that could break a task that
    # needs the whole document), but a very large bound asset is worth flagging:
    # it's re-sent on every scheduled fire and inflates each run's context.
    if len(context) > 200_000:
        log.warning("task=%s inlines %d chars of asset context every run (bound: %s) — "
                    "consider trimming the asset", task.name, len(context), ", ".join(names))
    return context


def _time_context(settings: Settings, now: datetime | None = None) -> str:
    """Tell the agent the current LOCAL date and time. The agent's own sense of "today"
    comes from the container clock, which is UTC and carries no hour — so an evening
    run in a zone behind UTC would believe it is already tomorrow, and no task could
    tell a 4 pm run from a 6 pm one. Uses the same zone the scheduler fires crons in
    (``settings.timezone``); an unknown zone falls back to UTC rather than failing the run."""
    try:
        tz = ZoneInfo(settings.timezone)
        zone_name = settings.timezone
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("unknown timezone %r — giving the agent UTC time", settings.timezone)
        tz, zone_name = timezone.utc, "UTC"
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    offset = local.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}" if offset else "+00:00"
    return (
        f"CURRENT TIME: {local.strftime('%A %Y-%m-%d %H:%M')} {local.tzname()} "
        f"({zone_name}, UTC{offset}; ISO {local.strftime('%Y-%m-%dT%H:%M')}{offset}). "
        "This is the authoritative local date and time of this run — use it, not any "
        "other date you may see, for today, tonight, the day of the week and the time of day.\n"
    )


def _memory_context(settings: Settings, task: Task) -> str:
    """Feed the agent what it reported LAST TIME so it can compare (Model B). This
    is the task's memory — the agent judges what changed against it, and returns a
    fresh full set that replaces it. Empty on the first run."""
    if not task.id:
        return ""
    prior = ledger.load_state(settings.db_path, task.id)
    if not prior:
        return ""
    lines = [
        "PREVIOUSLY REPORTED (your last observation of this watch — compare the live "
        "page to THIS and report what changed; if you cannot load the page, say "
        "could_not_check rather than assuming these are gone):",
    ]
    for o in prior:
        attrs = ", ".join(f"{k}={v}" for k, v in (o.attributes or {}).items())
        line = f"- key={o.item_key} | {o.title or '(no title)'}"
        if attrs:
            line += f" | {attrs}"
        lines.append(line)
    return "\n".join(lines) + "\n"


# Cap the "already shown" list fed back into the prompt so a long-running search
# can't bloat context unbounded. Rows are most-recently-seen first, so the cap keeps
# the items most likely to re-surface; anything past it may eventually re-appear
# (the same trade-off the catalog's own retention already makes).
_CATALOG_CONTEXT_CAP = 300


def _catalog_context(settings: Settings, task: Task) -> str:
    """When the task keeps a durable catalog, feed back everything it has EVER
    surfaced so the agent never re-shows an item. This is the CUMULATIVE "already
    shown" set (active AND gone), distinct from `_memory_context` above, which is
    only the last run's snapshot. Empty unless the task opts into the catalog. Pure
    read of an existing sidecar — it never writes and never affects run status."""
    if not task.id or not getattr(task, "catalog", False):
        return ""
    items = db.list_catalog_items(settings.db_path, task.id, limit=_CATALOG_CONTEXT_CAP + 1)
    if not items:
        return ""
    truncated = len(items) > _CATALOG_CONTEXT_CAP
    items = items[:_CATALOG_CONTEXT_CAP]
    lines = [
        "ALREADY SHOWN ON A PREVIOUS RUN (this task's durable catalog). Do NOT surface, "
        "re-report, or re-select ANY of these again — return only genuinely NEW items. A "
        "different item at the same company/source IS allowed: match on the whole "
        "title + company together, never the company alone.",
    ]
    for it in items:
        company = it.fields.get("company") or it.fields.get("Company") or ""
        line = f"- {it.title or '(no title)'}" + (f" @ {company}" if company else "")
        lines.append(line)
    if truncated:
        lines.append(f"(…{_CATALOG_CONTEXT_CAP} most-recent shown; older items omitted "
                     "and may re-appear — that's expected.)")
    return "\n".join(lines) + "\n"


def _task_folder(settings: Settings, task: Task):
    folder = settings.tasks_dir / str(task.id or "unknown")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _browser_ctx(settings: Settings):
    """Cookie sealing: a per-run separate-uid browser SSE server when isolation is on,
    else a no-op context (the agent spawns Playwright over stdio as itself, as before)."""
    if settings.isolate_browser:
        from . import browser_server
        return browser_server.BrowserServer(settings)
    return contextlib.nullcontext()


def _stage_document_inputs(settings: Settings, task: Task) -> list:
    """Bound BINARY assets (a .docx/.pdf/.xlsx the task should edit) as {name, data} to drop
    into the sandbox's ./in. Text assets are already inlined as context, so only real binary
    uploads (those with a stored blob) need staging as files."""
    staged: list = []
    if not task.id:
        return staged
    for name in db.list_task_assets(settings.db_path, task.id):
        a = db.get_asset(settings.db_path, name)
        if a and a.blob:
            try:
                staged.append({"name": a.name, "data": base64.b64decode(a.blob)})
            except (ValueError, TypeError):  # pragma: no cover - defensive
                pass
    return staged


def _save_produced_files(settings: Settings, task: Task, run: Run, produced: list) -> list:
    """Save files the document sandbox wrote to ./out as deliverables — binary ones keep their
    real bytes (base64 blob + guessed content-type) so they download intact."""
    saved = []
    out = _task_folder(settings, task) / "out"
    for f in produced:
        name = f.get("name", "deliverable")
        data: bytes = f.get("data", b"")
        if f.get("is_binary"):
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            obj = Deliverable(task_id=task.id or 0, run_id=run.run_id, name=name,
                              content="", content_type=ctype,
                              blob=base64.b64encode(data).decode("ascii"))
        else:
            obj = Deliverable(task_id=task.id or 0, run_id=run.run_id, name=name,
                              content=data.decode("utf-8", "replace"))
        obj.id = db.create_deliverable(settings.db_path, obj)
        try:  # a copy on disk for inspection (run-id-prefixed)
            out.mkdir(parents=True, exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in name) or "deliverable"
            (out / f"{run.run_id}-{safe}").write_bytes(data)
        except OSError:  # pragma: no cover - best effort
            pass
        saved.append(obj)
    if saved:
        log.info("saved %d sandbox file(s) for task=%s run=%s", len(saved), task.name, run.run_id)
    return saved


def _save_deliverables(settings: Settings, task: Task, run: Run, produced: list) -> list:
    saved = []
    for d in produced:
        obj = Deliverable(task_id=task.id or 0, run_id=run.run_id,
                          name=d["name"], content=d["content"])
        obj.id = db.create_deliverable(settings.db_path, obj)
        try:  # also drop a copy in the task folder for inspection (run_id-prefixed
              # so same-named deliverables from different runs don't overwrite)
            out = _task_folder(settings, task) / "out"
            out.mkdir(parents=True, exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in d["name"]) or "deliverable"
            (out / f"{run.run_id}-{safe}").write_text(d["content"], encoding="utf-8")
        except OSError:  # pragma: no cover - best effort
            pass
        saved.append(obj)
    if saved:
        log.info("saved %d deliverable(s) for task=%s run=%s", len(saved), task.name, run.run_id)
    return saved


def _prune_deliverables(settings: Settings, task: Task) -> None:
    """Enforce the deliverable-retention cap: keep only the newest N produced files
    per task (0 = keep all), dropping older DB rows AND the on-disk inspection copies
    ``_save_deliverables`` wrote. Best-effort — never fails a run."""
    keep = appconfig.deliverable_retention_per_task(settings.db_path, settings)
    if keep <= 0 or not task.id:
        return
    try:
        retained = set(db.prune_deliverables(settings.db_path, task.id, keep))
    except Exception:  # pragma: no cover - retention must never break a run
        log.exception("deliverable pruning failed for task=%s", task.name)
        return
    # A run's on-disk copies are named "<run_id>-<name>"; drop any whose run_id no
    # longer has a deliverable row (run_id is a 10-char hex, so it holds no '-').
    out = _task_folder(settings, task) / "out"
    if out.is_dir():
        for f in out.iterdir():
            if f.name.split("-", 1)[0] not in retained:
                try:
                    f.unlink()
                except OSError:  # pragma: no cover - best effort
                    pass


def _prepare_private_emails(settings: Settings, task: Task, run: Run, emails: list,
                            produced_files: "list | None" = None) -> list:
    """Render each agent-declared email's attachments into real files, archive each as a
    deliverable so it's viewable on the dashboard, and return prepared emails whose
    attachments are rendered ``(filename, bytes, mimetype)`` tuples for _finish to send.

    An attachment can be one of:
    * ``{"file": "<name>"}`` — attach a file the sandbox wrote to ./out verbatim (used to
      deliver a resume the agent edited IN PLACE, preserving its exact Word formatting);
      add ``"convert": "pdf"`` to render that .docx to a faithful PDF via LibreOffice.
    * ``{"format"/"markdown"/"rows"/"content": …}`` — the text-native path, rendered by
      `render.render_attachment` (unchanged, backward-compatible)."""
    import base64

    produced = {f.get("name"): f.get("data", b"") for f in (produced_files or [])
                if isinstance(f, dict) and f.get("name")}
    prepared = []
    for e in (emails or []):
        if not isinstance(e, dict):
            continue
        rendered = []
        for a in (e.get("attachments") or []):
            if not isinstance(a, dict):
                continue
            src = a.get("file")
            if src and src in produced:
                raw = produced[src]
                if str(a.get("convert", "")).lower() == "pdf":
                    try:  # faithful docx -> PDF via LibreOffice
                        data = render.docx_to_pdf(raw)
                    except Exception:
                        log.exception("docx->pdf failed task=%s file=%s", task.name, src)
                        continue
                    filename = render._with_ext(a.get("name") or src, "pdf")
                    mimetype = render.PDF_MIME
                    pages = render.pdf_page_count(data)
                    if pages > 2 and "resume" in (a.get("name", "") + src).lower():
                        log.warning("task=%s: tailored resume PDF is %d pages (>2) — %s",
                                    task.name, pages, a.get("name") or src)
                else:  # attach the produced file verbatim (e.g. the in-place-edited .docx)
                    data = raw
                    filename = a.get("name") or src
                    mimetype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            else:  # text-native path (markdown/rows/content) — unchanged
                filename, data, mimetype = render.render_attachment(a)
            filename = notify._safe_filename(filename)
            rendered.append((filename, data, mimetype))
            if mimetype.startswith("text/"):
                dv = Deliverable(task_id=task.id or 0, run_id=run.run_id, name=filename,
                                 content=data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data),
                                 content_type="text/plain")
            else:
                dv = Deliverable(task_id=task.id or 0, run_id=run.run_id, name=filename,
                                 content="", content_type=mimetype,
                                 blob=base64.b64encode(data).decode("ascii"))
            try:
                db.create_deliverable(settings.db_path, dv)
            except Exception:  # pragma: no cover - archiving is best-effort
                log.exception("failed to archive private-email attachment for task=%s", task.name)
        prepared.append({"subject": e.get("subject", ""),
                         "body": e.get("body", ""), "attachments": rendered})
    if prepared:
        log.info("task=%s prepared %d private email(s) with %d attachment(s)",
                 task.name, len(prepared), sum(len(p["attachments"]) for p in prepared))
    return prepared


def _prev_terminal_status(settings: Settings, task: Task, current_run_id: str):
    """Status of this task's most recent PRIOR completed run (skipping this run and
    any pending/running rows). Used to throttle repeat error/blocked alerts so a
    task that stays broken doesn't fire the same warning on every run."""
    if not task.id:
        return None
    for r in db.recent_runs(settings.db_path, limit=5, task_id=task.id):
        if r.run_id == current_run_id or r.status in (RunStatus.PENDING, RunStatus.RUNNING):
            continue
        return r.status
    return None


def _token_attributes(run: Run) -> dict:
    """Span attributes for the run's token usage — empty when the agent reported none.

    Emits our own ``run.tokens.*`` names plus the OpenInference names Phoenix reads
    (``llm.token_count.*`` / ``llm.model_name``). The span is a whole agent run, not a
    single LLM call, so it is tagged ``openinference.span.kind=AGENT``. In OpenInference
    "prompt" counts ALL input tokens, cached ones included; the cache split rides
    ``prompt_details``."""
    t = run.tokens or {}
    if not t:
        return {}
    inp, out = t.get("input", 0), t.get("output", 0)
    cr, cw = t.get("cache_read", 0), t.get("cache_write", 0)
    prompt = inp + cr + cw
    attrs = {
        "run.tokens.input": inp,
        "run.tokens.output": out,
        "run.tokens.cache_read": cr,
        "run.tokens.cache_write": cw,
        "openinference.span.kind": "AGENT",
        "llm.token_count.prompt": prompt,
        "llm.token_count.completion": out,
        "llm.token_count.total": prompt + out,
        "llm.token_count.prompt_details.cache_read": cr,
        "llm.token_count.prompt_details.cache_write": cw,
    }
    if run.model:
        attrs["llm.model_name"] = run.model
    return attrs


def _finish(settings: Settings, task: Task, run: Run, started: float,
            slack: SlackClient | None,
            changes: list | None = None,
            proposal: PromptProposal | None = None,
            deliverables: list | None = None,
            notify_status: bool = True,
            private_emails: list | None = None,
            login_sites: str = "",
            pending_actions: list | None = None) -> Run:
    run.duration_s = round(time.monotonic() - started, 2)
    run.finished_at = now_utc()
    db.finish_run(settings.db_path, run)
    log.info("RUN END task=%s run=%s status=%s new=%d dur=%.1fs cost=$%.4f",
             task.name, run.run_id, run.status.value, run.new_findings,
             run.duration_s, run.cost_usd)
    # Observability (no-op unless UNDERSTUDY_OTEL_ENDPOINT is set): one span per run,
    # structural metadata only. Fires here so it captures normal, errored, AND
    # timed-out runs (all converge on _finish).
    telemetry.emit_run(
        settings, name="understudy.run", start_monotonic=started,
        attributes={
            "task.name": task.name,
            "task.mode": task.mode.value,
            "run.id": run.run_id,
            "run.status": run.status.value,
            "run.duration_s": run.duration_s,
            "run.cost_usd": run.cost_usd,
            "run.new_findings": run.new_findings,
            "run.error": (run.error or "")[:200],
            **_token_attributes(run),
        })
    # Apply this task's email policy: whether it emails at all (per-task inherit/
    # always/never over the global toggle). Run notifications go to the plain base
    # address (no plus-tag — they're just a "here's what happened" ping, like Slack).
    # The private-email connector does its own +tag routing (task.private_email_tag).
    email = dataclasses.replace(
        make_email(settings),
        enabled=resolve.email_enabled_for_task(settings, task),
        to_addr=resolve.email_recipient(settings),
    )
    if slack is not None:
        try:
            # Interactive when a Socket Mode listener is configured (app token present):
            # proposals and write-action approvals then carry buttons, not just text.
            interactive = bool(resolve.slack_app_token(settings))
            # STATUS warnings only (error / needs_login / blocked / could_not_check).
            # `notify_status` is False when this warning repeats a state the owner was
            # already told about (still-broken, still-logged-out) — stay quiet.
            if notify_status:
                notify_run(slack, task.name, login_sites, run)
            if proposal is not None:
                notify_proposal(slack, task.name, proposal, interactive=interactive)
            if pending_actions:
                notify_pending_actions(
                    slack, task, pending_actions, interactive=interactive,
                    plain_text=_pending_actions_message(task, pending_actions))
        except Exception:
            log.exception("failed to send Slack notification for run=%s", run.run_id)
    # The agent's change lines + deliverables → Slack + email (both "notify me" only).
    # Honor the per-task Slack policy: slack_mode='never' mutes the routine change ping
    # on Slack (email still gets it). Error/needs-login alerts (notify_run above) and
    # action approvals are deliberately NOT muted — Slack stays the "needs you" channel.
    slack_for_changes = slack if resolve.slack_enabled_for_task(settings, task) else None
    try:
        notify.notify_result(settings, task, run, changes or [], deliverables or [], slack_for_changes, email)
    except Exception:
        log.exception("failed to send change/deliverable notification for run=%s", run.run_id)
    # STATUS warnings also go to EMAIL (Slack got them via notify_run above) — same
    # transition throttle, so an email-only user still hears "couldn't check" etc.
    if notify_status and email is not None:
        sm = notify.status_message(task, run, sites=login_sites)
        if sm:
            try:
                email.send(sm[0], sm[1], html=sm[2])
            except Exception:
                log.exception("failed to email status warning for run=%s", run.run_id)
    # Pending actions await the owner's approval — also email (plain text, tokens inert),
    # so an email-only user learns to approve on the dashboard.
    if pending_actions and email is not None:
        try:
            n = len(pending_actions)
            lead = (f"{n} action(s) await your approval. This write task planned them but did "
                    f"NOT perform them (it holds no write tools until you approve) — approve "
                    f"or decline on the task's page in the dashboard.")
            bullets = [a.description + (f" [{a.capability}]" if a.capability else "")
                       + (" — IRREVERSIBLE" if a.irreversible else "")
                       for a in pending_actions[:8]]
            if n > 8:
                bullets.append(f"…and {n - 8} more.")
            html = notify.system_email(task.name, lead, badge="✋ Approval needed", bullets=bullets)
            email.send(f"[Understudy] {n} action(s) await approval — {task.name}",
                       _pending_actions_message(task, pending_actions, escape=False), html=html)
        except Exception:
            log.exception("failed to email pending-actions notice for run=%s", run.run_id)
    # "Send Private Emails" connector: deliver the agent-composed emails to the owner
    # (locked to the owner's own address, capped). Outside the lock — network I/O.
    if private_emails:
        try:
            notify.send_private_emails(settings, task, private_emails)
        except Exception:
            log.exception("failed to send private emails for run=%s", run.run_id)
    return run


def _apply_login_health(settings: Settings, result) -> list[str]:
    """Update per-domain session health from the agent's ``logins`` report — one health
    row per domain, keyed on the registrable domain so it lines up with the Logins
    panel's cookie domains. The agent is the sole source of login state (there is no
    task-level site label). Returns the domains that TRANSITIONED into logged-out this
    run — the ones worth a one-time re-login nudge."""
    reports = result.logins if isinstance(getattr(result, "logins", None), list) else []
    new_logouts: list[str] = []
    for r in reports:
        domain = sessions.domain_key(str(r.get("domain", "")))
        if not domain:
            continue
        authed = r.get("state") == "authenticated"
        state = SessionState.HEALTHY if authed else SessionState.LOGGED_OUT
        prior = db.get_session(settings.db_path, domain)
        _touch_session(settings, domain, state,
                       "run ok" if authed else "agent reported needs_login")
        if not authed and (prior is None or prior.state != SessionState.LOGGED_OUT):
            new_logouts.append(domain)
    return new_logouts


def verify_login(settings: Settings, domain: str,
                 run_cli: agent_mod.RunCli = agent_mod._default_run_cli) -> dict:
    """On-demand login check for the Logins panel: drive the REAL browser to
    ``domain`` and report whether the saved session is still signed in. Read-only,
    task-less, no notifications — its only side effect is updating that domain's
    session-health row (via the agent's ``logins`` report). Runs under the shared
    run lock so it never collides with a scheduled run. Returns
    ``{"state": authenticated|needs_login|could_not_check|error, "message": str}``."""
    domain = sessions.domain_key(domain)
    if not domain:
        return {"state": "error", "message": "invalid domain"}
    task = Task(
        name=f"verify:{domain}",
        schedule="manual",
        mode=TaskMode.READ,
        capabilities=["web"],
        prompt=(
            f"LOGIN CHECK — verify a saved login only; take NO actions.\n"
            f"Open https://{domain} in the browser and determine whether you are currently "
            f'signed in there (an account name / avatar / "my account", versus a sign-in or '
            f"login wall).\n"
            f'Report your finding in the `logins` field ONLY: '
            f'[{{"domain": "{domain}", "state": "authenticated" or "needs_login"}}]. '
            f"Do NOT click, buy, message, or change anything. Set outcome to \"no_change\", "
            f"put a one-line human note in summary, and leave state / changes / deliverables "
            f'empty. If the page will not load, use outcome "could_not_check".'
        ),
    )
    log.info("VERIFY LOGIN domain=%s", domain)
    env = agent_mod.agent_env(settings, dict(os.environ))
    mcp_path, grants, is_temp = mcp_runtime.prepare(settings, task)
    try:
        with run_lock(settings):
            _clear_stale_browser_locks(settings)  # a prior run's browser may have left locks
            with _browser_ctx(settings):          # cookie sealing: separate-uid browser when on
                result = agent_mod.run_agent(settings, task, env, run_cli=run_cli,
                                             mcp_config_path=mcp_path, extra_allowed_tools=grants)
            _apply_login_health(settings, result)
    finally:
        if is_temp and mcp_path:
            try:
                mcp_path.unlink()
            except OSError:  # pragma: no cover - best effort
                pass
    if result.status == "error":
        return {"state": "error", "message": result.error or "agent error"}
    for item in (result.logins or []):
        if sessions.domain_key(str(item.get("domain", ""))) == domain \
                and item.get("state") in ("authenticated", "needs_login"):
            return {"state": item["state"], "message": result.summary or ""}
    # No usable per-domain verdict — treat as "couldn't check" (state left unchanged).
    return {"state": "could_not_check",
            "message": result.note or result.summary or "no login state reported"}


def forget_login(settings: Settings, domain: str) -> int:
    """Forget a saved login: delete that domain's cookies from the browser profile
    (logs you out of / clears that site) and drop any session-health row. Acquires the
    run lock NON-BLOCKING so it never writes the Cookies DB mid-browse — raises
    ``RunLockBusy`` if a run or interactive login is active. Returns cookies cleared."""
    domain = sessions.domain_key(domain)
    if not domain:
        return 0
    with run_lock(settings, blocking=False):
        n = sessions.delete_cookies(settings.profile_dir, domain)
    db.delete_session(settings.db_path, domain)
    log.info("forgot login domain=%s (%d cookies cleared)", domain, n)
    return n


def _clear_stale_browser_locks(settings: Settings) -> None:
    """Remove a persistent Chromium's ``Singleton*`` lock files from the browser
    profile. A prior run's browser can exit without cleaning these up, which then
    makes the NEXT run fail with 'Browser is already in use for <profile>'. Safe to
    call INSIDE the run lock — it guarantees no other Understudy run or interactive
    login is driving the browser, so any lock present is stale (same approach as
    ``scripts/login.sh``)."""
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            (settings.profile_dir / name).unlink()
        except (FileNotFoundError, OSError):
            pass


def _touch_session(settings: Settings, site: str, state: SessionState, note: str) -> None:
    if not site:
        return
    now = now_utc()
    db.upsert_session(
        settings.db_path,
        SessionHealth(
            site=site, state=state,
            last_ok=now if state == SessionState.HEALTHY else "",
            last_checked=now, note=note,
        ),
    )

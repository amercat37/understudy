"""Understudy — the dashboard (Flask, localhost-only).

The whole app is driven from here — you never edit a file. Add, edit, and delete
tasks; set the global and per-task safety mode; store credentials, the Claude
token, and the Slack token in the encrypted vault; bind exactly the credentials a
task needs; toggle Slack; and start an interactive login (noVNC) to seed a
session. The database is the single source of truth.

Security invariants
-------------------
* **Localhost only.** Binds to 127.0.0.1; reach it over an SSH tunnel, never the
  open internet. A password (first-run setup) still gates every page.
* **Write-only secrets.** Secret *values* are never rendered back — pages show
  status ("set ✓") only. Values are decrypted solely at point of use, never here.
* **Read-first by default.** External-service writes require flipping the safety
  mode, globally or per task; the default is read-only.
"""
from __future__ import annotations

import re

from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template,
                   request, session, url_for)

from . import appconfig, control, db, mcp_runtime, notify, prompt_suggest, resolve, safety, sessions, webauth, websecurity
from .config import Settings
from .logging_setup import get_logger
from .models import McpServer, PendingActionStatus, ProposalStatus, Task, TaskMode
from .runner import create_pending_run, execute_run, forget_login, verify_login
from .runlock import RunLockBusy
from .sessions import LoginLauncher
from .slack import make_slack
from .vault import Vault, VaultError

log = get_logger("web")

# Secret kinds a person creates from the Secrets tab (system tokens live in Settings).
USER_SECRET_KINDS = ["site_login", "ssh_key", "api_key", "totp"]
SYSTEM_SECRETS = ["claude_token", "slack_bot_token", "slack_app_token", "email_password"]

# Names become identifiers, URL segments, and JS-string values, so keep them
# strictly safe (also blocks any HTML/JS-injection via a crafted name).
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _valid_name(name: str) -> bool:
    return bool(name) and bool(_NAME_RE.match(name))


def _asset_name_from_filename(filename: str) -> str:
    """Derive a valid, safe asset name from an uploaded filename (basename only,
    disallowed chars → '_'). Returns '' if nothing usable remains."""
    import os
    base = os.path.basename(filename or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip("._-")
    return cleaned[:120] if cleaned and _NAME_RE.match(cleaned) else ""


def create_app(settings: Settings) -> Flask:
    app = Flask(__name__)
    app.config["SETTINGS"] = settings
    app.secret_key = webauth.session_secret(settings)
    launcher = LoginLauncher(settings)  # one interactive login at a time
    app.config["LAUNCHER"] = launcher
    verifier = sessions.VerifyTracker()  # tracks on-demand "Verify login" checks
    app.config["VERIFIER"] = verifier
    # Background workers for manual "Run now" so the request returns instantly
    # (the run itself is serialized by the cross-process run lock). Tests replace
    # this with a stub so no real agent is spawned.
    from concurrent.futures import ThreadPoolExecutor
    app.config["RUN_EXECUTOR"] = ThreadPoolExecutor(max_workers=2, thread_name_prefix="run")

    # Trust the proxy (when configured) BEFORE anything reads request scheme/IP.
    websecurity.apply_proxy_fix(app, settings)
    # Session-cookie hardening. Secure follows behind_proxy unless overridden;
    # HttpOnly + SameSite=Lax always (Lax also blunts cross-site CSRF).
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=settings.cookie_secure(),
    )
    login_guard = websecurity.LoginGuard(settings)
    post_limiter = websecurity.PostLimiter(settings)
    app.config["LOGIN_GUARD"] = login_guard

    def vault() -> Vault:
        return Vault(settings)

    @app.context_processor
    def inject_globals():
        st = resolve.status(settings)
        return {"cfg": st, "read_only": st.get("read_only", True),
                "authed": webauth.is_authenticated(),
                "write_capabilities": _WRITE_CAP_UI}

    @app.context_processor
    def inject_csrf():
        from markupsafe import Markup
        token = websecurity.get_csrf_token()

        def csrf_input():
            return Markup(f'<input type="hidden" name="csrf_token" value="{token}">')
        return {"csrf_token": token, "csrf_input": csrf_input}

    @app.after_request
    def _no_store(resp):
        # Dashboard pages are dynamic and per-session (pending approvals, MCP status, run
        # state) — never let the browser serve a stale cached copy. Static files may cache.
        if not request.path.startswith("/static"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    # Endpoints that never require auth/CSRF (health probes, static).
    _OPEN = {"healthz", "static"}

    @app.before_request
    def _guard_request():
        endpoint = request.endpoint or ""
        if endpoint in _OPEN:
            return None
        ip = websecurity.client_ip()
        if request.method == "POST":
            # Global per-IP POST cap (abuse blunting).
            if settings.rate_limit_enabled and not post_limiter.allow(ip):
                log.warning("POST rate limit hit: ip=%s path=%s", ip, request.path)
                return ("Too many requests. Slow down.", 429)
            # CSRF on every state-changing request.
            if settings.csrf_enabled and not websecurity.csrf_ok():
                log.warning("CSRF check failed: ip=%s path=%s", ip, request.path)
                return ("Bad or missing CSRF token.", 400)
            # Audit trail: who did what, from where.
            log.info("action: %s %s from ip=%s", request.method, request.path, ip)
        return None

    @app.route("/healthz")
    def healthz():
        return "ok", 200

    # ---- auth ----------------------------------------------------------
    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        if appconfig.password_is_set(settings.db_path):
            return redirect(url_for("login"))
        if request.method == "POST":
            pw = request.form.get("password", "")
            confirm = request.form.get("confirm", "")
            if len(pw) < 8:
                flash("Choose a password of at least 8 characters.", "error")
            elif pw != confirm:
                flash("The two passwords don't match.", "error")
            else:
                appconfig.set_password(settings.db_path, pw)
                session["auth"] = True
                log.info("dashboard password set (first-run)")
                return redirect(url_for("index"))
        return render_template("setup.html", active="")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not appconfig.password_is_set(settings.db_path):
            return redirect(url_for("setup"))
        if request.method == "POST":
            ip = websecurity.client_ip()
            wait = login_guard.retry_after(ip) if settings.rate_limit_enabled else 0
            if wait:
                flash(f"Too many attempts. Try again in {wait // 60 + 1} minute(s).", "error")
                return render_template("login.html", active=""), 429
            if appconfig.check_password(settings.db_path, request.form.get("password", "")):
                login_guard.record_success(ip)
                session["auth"] = True
                log.info("login success from ip=%s", ip)
                return redirect(url_for("index"))
            login_guard.record_failure(ip)
            log.warning("login failure from ip=%s", ip)
            flash("Wrong password.", "error")
        return render_template("login.html", active="")

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ---- tasks ---------------------------------------------------------
    @app.route("/")
    @webauth.login_required
    def index():
        tasks = db.list_tasks(settings.db_path)
        runs = db.recent_runs(settings.db_path, limit=25)
        action_counts = db.action_counts_by_task(settings.db_path)
        total_pending = sum(c.get("pending", 0) for c in action_counts.values())
        total_approved = sum(c.get("approved", 0) for c in action_counts.values())
        return render_template("index.html", active="home", tasks=tasks, runs=runs,
                               action_counts=action_counts, total_pending=total_pending,
                               total_approved=total_approved)

    @app.route("/task/<name>")
    @webauth.login_required
    def task_detail(name):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        versions = db.list_prompt_versions(settings.db_path, task.id)
        runs = db.recent_runs(settings.db_path, limit=50, task_id=task.id)
        bound = db.list_task_credentials(settings.db_path, task.id)
        secrets = vault().list_status()
        pending = db.list_proposals(settings.db_path, task_id=task.id,
                                    status=ProposalStatus.PENDING)
        pending_actions = db.list_pending_actions(settings.db_path, task_id=task.id,
                                                  status=PendingActionStatus.PENDING)
        approved_actions = db.list_pending_actions(settings.db_path, task_id=task.id,
                                                   status=PendingActionStatus.APPROVED)
        observations = db.list_observations(settings.db_path, task.id)
        # Tracked-field journal (only when the task opts in): recent value changes,
        # plus a key→title map so the template can name items whose history outlives
        # the (possibly pruned) observation.
        field_history = (db.list_field_history(settings.db_path, task.id, limit=100)
                         if task.tracked_fields else [])
        obs_titles = {o.item_key: (o.title or o.item_key) for o in observations}
        # Persistent catalog (only when the task opts in): the durable, deduplicated
        # record of everything ever seen, active items first then gone.
        catalog_items = (db.list_catalog_items(settings.db_path, task.id, limit=500)
                         if task.catalog else [])
        assets = db.list_assets(settings.db_path)
        bound_assets = db.list_task_assets(settings.db_path, task.id)
        deliverables = db.list_deliverables(settings.db_path, task.id, limit=20)
        chat = db.list_chat_messages(settings.db_path, task.id)
        mcp_servers = db.list_mcp_servers(settings.db_path)
        bound_mcp = db.list_task_mcp_servers(settings.db_path, task.id)
        return render_template("task.html", active="home", task=task, versions=versions,
                               runs=runs, bound=bound, secrets=secrets,
                               user_kinds=USER_SECRET_KINDS, pending=pending,
                               self_edits_on=resolve.self_edits_allowed(settings, task),
                               pending_actions=pending_actions,
                               approved_actions=approved_actions,
                               observations=observations, assets=assets,
                               field_history=field_history, obs_titles=obs_titles,
                               catalog_items=catalog_items,
                               bound_assets=bound_assets, deliverables=deliverables, chat=chat,
                               mcp_servers=mcp_servers, bound_mcp=bound_mcp)

    def _form_ctx(existing=None):
        """Binding checklists for the task form: available items + currently-bound sets,
        so a task can be born fully configured and 'Save & run now' is meaningful."""
        return {
            # Only USER secrets are task-bindable — never system tokens (claude/slack/email)
            # or the MCP auth secrets (mcp:*), which are app infrastructure.
            "all_secrets": [s for s in vault().list_status() if s["kind"] in USER_SECRET_KINDS],
            "all_assets": db.list_assets(settings.db_path),
            "all_mcp": db.list_mcp_servers(settings.db_path),
            "bound_secrets": (db.list_task_credentials(settings.db_path, existing.id) if existing else []),
            "bound_assets": (db.list_task_assets(settings.db_path, existing.id) if existing else []),
            "bound_mcp": (db.list_task_mcp_servers(settings.db_path, existing.id) if existing else []),
        }

    def _apply_bindings(task_name, form):
        """Persist credential/asset/MCP bindings chosen on the task form (create OR edit)."""
        saved = db.get_task(settings.db_path, task_name)
        if not saved:
            return
        # Only user-kind secrets are bindable — never system tokens or mcp:* secrets.
        user_secrets = {s["name"] for s in vault().list_status() if s["kind"] in USER_SECRET_KINDS}
        secret_names = [n for n in form.getlist("secret_names") if n in user_secrets]
        db.set_task_credentials(settings.db_path, saved.id, secret_names)
        db.set_task_assets(settings.db_path, saved.id, form.getlist("asset_names"))
        # A read task never binds a WRITE MCP server (harmless at run time — the tools are
        # gated — but we keep the stored state honest, matching the greyed-out UI).
        mcp_names = form.getlist("mcp_names")
        if saved.mode != TaskMode.WRITE:
            write_servers = {s.name for s in db.list_mcp_servers(settings.db_path) if s.is_write}
            mcp_names = [n for n in mcp_names if n not in write_servers]
        db.set_task_mcp_servers(settings.db_path, saved.id, mcp_names)

    def _warn_unserved_write_caps(task_name):
        """Flash a warning if the task holds an MCP-delivered write cap (slack_write /
        sql_write / ssh / calendar_write) with no write-mode MCP server bound — otherwise the
        cap passes plan+approve but has no tool to run at execute time."""
        saved = db.get_task(settings.db_path, task_name)
        if not saved or saved.mode != TaskMode.WRITE:
            return
        bound = set(db.list_task_mcp_servers(settings.db_path, saved.id))
        has_write_mcp = any(s.is_write for s in db.list_mcp_servers(settings.db_path)
                            if s.name in bound)
        unserved = safety.unserved_write_capabilities(saved, has_write_mcp)
        if unserved:
            flash(f"Heads up: {', '.join(unserved)} need a bound MCP write server to run — the "
                  f"agent has no built-in tool for them, so an approved action will fail at "
                  f"execute time. Bind an MCP server that provides these actions on this task.",
                  "warn")

    @app.route("/task/new", methods=["GET", "POST"])
    @webauth.login_required
    def new_task():
        if request.method == "POST":
            task, err = _task_from_form(request.form)
            if err:
                flash(err, "error")
                return render_template("task_form.html", active="home", task=None,
                                       form=request.form, mode="new", **_form_ctx())
            if db.get_task(settings.db_path, task.name):
                flash(f"A task named {task.name!r} already exists.", "error")
                return render_template("task_form.html", active="home", task=None,
                                       form=request.form, mode="new", **_form_ctx())
            db.upsert_task(settings.db_path, task)
            _apply_bindings(task.name, request.form)
            log.info("task %s created via dashboard", task.name)
            flash(f"Task {task.name!r} created.", "ok")
            _warn_unserved_write_caps(task.name)
            if request.form.get("action") == "save_run":
                return _kick_run(task.name)
            return redirect(url_for("task_detail", name=task.name))
        return render_template("task_form.html", active="home", task=None, form={}, mode="new",
                               **_form_ctx())

    def _kick_run(name):
        """Queue an async run and jump to its live page (Save & run)."""
        fresh = db.get_task(settings.db_path, name)
        run = create_pending_run(settings, fresh)
        app.config["RUN_EXECUTOR"].submit(execute_run, settings, fresh, run, slack=make_slack(settings))
        return redirect(url_for("run_detail", run_id=run.run_id))

    @app.route("/task/<name>/edit", methods=["GET", "POST"])
    @webauth.login_required
    def edit_task(name):
        existing = db.get_task(settings.db_path, name)
        if not existing:
            abort(404)
        if request.method == "POST":
            task, err = _task_from_form(request.form, existing=existing)
            if err:
                flash(err, "error")
                return render_template("task_form.html", active="home", task=existing,
                                       form=request.form, mode="edit", **_form_ctx(existing))
            db.upsert_task(settings.db_path, task)
            _apply_bindings(task.name, request.form)
            log.info("task %s edited via dashboard", task.name)
            flash("Saved.", "ok")
            _warn_unserved_write_caps(task.name)
            if request.form.get("action") == "save_run":
                return _kick_run(task.name)
            return redirect(url_for("task_detail", name=task.name))
        return render_template("task_form.html", active="home", task=existing,
                               form=_task_to_form(existing), mode="edit", **_form_ctx(existing))

    @app.route("/task/<name>/delete", methods=["POST"])
    @webauth.login_required
    def delete_task(name):
        if not db.get_task(settings.db_path, name):
            abort(404)
        result = control.delete(settings, name)   # rows + the task's folder, run-lock guarded
        if not result["ok"]:
            flash(f"Task {name!r} not deleted: {result['error']}.", "error")
            return redirect(url_for("task_detail", name=name))
        log.info("task %s deleted via dashboard", name)
        flash(f"Task {name!r} deleted.", "ok")
        return redirect(url_for("index"))

    @app.route("/task/suggest", methods=["POST"])
    @webauth.login_required
    def suggest_prompt():
        mode = ""
        if request.is_json:
            body = request.get_json(silent=True)
            body = body if isinstance(body, dict) else {}
            draft = body.get("prompt", "")
            mode = body.get("mode", "")
        else:
            draft = request.form.get("prompt", "")
            mode = request.form.get("mode", "")
        result = prompt_suggest.suggest(settings, draft, write_mode=(mode == "write"))
        return jsonify({"ok": result.ok, "suggestion": result.suggestion,
                        "warnings": result.warnings,
                        "notes": result.notes, "error": result.error})

    @app.route("/task/<name>/credentials", methods=["POST"])
    @webauth.login_required
    def bind_credentials(name):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        chosen = request.form.getlist("secret_names")
        db.set_task_credentials(settings.db_path, task.id, chosen)
        log.info("task %s credential binding updated (%d secrets)", name, len(chosen))
        flash("Credential binding updated.", "ok")
        return redirect(url_for("task_detail", name=name))

    @app.route("/settings/test/<kind>", methods=["POST"])
    @webauth.login_required
    def test_credential(kind):
        # Read-only credential check for the dashboard 'Test' buttons — verifies a
        # token/password works; never sends, posts, or changes anything.
        from . import credtest
        ok, message = credtest.run_test(settings, kind)
        return jsonify({"ok": ok, "message": message})

    @app.route("/deliverable/<int:deliverable_id>")
    @webauth.login_required
    def download_deliverable(deliverable_id):
        # Let the owner actually READ a produced document (otherwise it's only
        # reachable if email is configured). Safe by construction: looked up by
        # integer id (no path/traversal), served as text/plain with an attachment
        # disposition so agent-authored content can never render/execute as HTML,
        # and the filename is sanitized (control chars / separators stripped).
        d = db.get_deliverable(settings.db_path, deliverable_id)
        if not d:
            abort(404)
        safe = notify._safe_filename(d.name)
        if d.blob:                                   # rendered binary (xlsx/pdf/docx)
            import base64
            body = base64.b64decode(d.blob)
            mimetype = d.content_type or "application/octet-stream"
        else:                                        # text
            body = d.content
            mimetype = "text/plain; charset=utf-8"
        return Response(
            body,
            mimetype=mimetype,
            headers={"Content-Disposition": f'attachment; filename="{safe}"',
                     "X-Content-Type-Options": "nosniff"},
        )

    @app.route("/task/<name>/proposal/<int:proposal_id>/accept", methods=["POST"])
    @webauth.login_required
    def accept_proposal(name, proposal_id):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        updated = db.apply_proposal(settings.db_path, proposal_id)
        if updated:
            log.info("accepted prompt proposal id=%s for task=%s (new v%d)",
                     proposal_id, name, updated.prompt_version)
            flash("Proposal accepted — it's now the task's prompt (a new version).", "ok")
        else:
            flash("That proposal is no longer pending.", "warn")
        return redirect(url_for("task_detail", name=name))

    @app.route("/task/<name>/proposal/<int:proposal_id>/decline", methods=["POST"])
    @webauth.login_required
    def decline_proposal(name, proposal_id):
        if not db.get_task(settings.db_path, name):
            abort(404)
        db.decide_proposal(settings.db_path, proposal_id, ProposalStatus.DECLINED)
        log.info("declined prompt proposal id=%s for task=%s", proposal_id, name)
        flash("Proposal declined. The prompt is unchanged.", "ok")
        return redirect(url_for("task_detail", name=name))

    # ---- confirm-before-irreversible: approve/decline are DECISIONS ONLY (no run); a
    #      single "Run approved" then carries out all approved actions in one execute run.

    @app.route("/task/<name>/action/<int:action_id>/approve", methods=["POST"])
    @webauth.login_required
    def approve_action(name, action_id):
        if not db.get_task(settings.db_path, name):
            abort(404)
        approved = db.decide_pending_action(settings.db_path, action_id,
                                            PendingActionStatus.APPROVED)
        if not approved:
            flash("That action is no longer pending.", "warn")
        else:
            log.info("approved pending action id=%s for task=%s (awaiting run)", action_id, name)
            flash("Approved — it will run when you click “Run approved”. Nothing has run yet.", "ok")
        return redirect(url_for("task_detail", name=name))

    @app.route("/task/<name>/action/<int:action_id>/decline", methods=["POST"])
    @webauth.login_required
    def decline_action(name, action_id):
        if not db.get_task(settings.db_path, name):
            abort(404)
        db.decide_pending_action(settings.db_path, action_id, PendingActionStatus.DECLINED)
        log.info("declined pending action id=%s for task=%s", action_id, name)
        flash("Action declined. Nothing was done.", "ok")
        return redirect(url_for("task_detail", name=name))

    # ---- persistent catalog: the owner annotates a catalog row (status + notes). These
    #      owner-set fields are never touched by a run, so a later run can't clobber them.
    @app.route("/task/<name>/catalog/<int:item_id>/edit", methods=["POST"])
    @webauth.login_required
    def edit_catalog_item(name, item_id):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        item = db.get_catalog_item(settings.db_path, item_id)
        if not item or item.task_id != task.id:
            abort(404)   # never let an id from another task be edited via this task
        owner_status = (request.form.get("owner_status", "") or "").strip()[:80]
        owner_notes = (request.form.get("owner_notes", "") or "").strip()[:2000]
        db.set_catalog_owner(settings.db_path, item_id,
                             owner_status=owner_status, owner_notes=owner_notes)
        log.info("catalog item id=%s annotated for task=%s (status=%r)",
                 item_id, name, owner_status)
        flash("Saved.", "ok")
        return redirect(url_for("task_detail", name=name) + "#catalog")

    @app.route("/task/<name>/actions/<decision>_all", methods=["POST"])
    @webauth.login_required
    def decide_all_actions(name, decision):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        if decision not in ("approve", "decline"):
            abort(404)
        status = (PendingActionStatus.APPROVED if decision == "approve"
                  else PendingActionStatus.DECLINED)
        n = 0
        for a in db.list_pending_actions(settings.db_path, task_id=task.id,
                                         status=PendingActionStatus.PENDING):
            if db.decide_pending_action(settings.db_path, a.id, status):
                n += 1
        flash(f"{decision.capitalize()}d {n} action(s)."
              + (" Click “Run approved” to carry them out." if decision == "approve" else ""), "ok")
        return redirect(url_for("task_detail", name=name))

    @app.route("/task/<name>/actions/run", methods=["POST"])
    @webauth.login_required
    def run_approved_actions(name):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        approved = db.list_pending_actions(settings.db_path, task_id=task.id,
                                           status=PendingActionStatus.APPROVED)
        if not approved:
            flash("No approved actions to run.", "warn")
            return redirect(url_for("task_detail", name=name))
        # One execute run carries out ALL approved actions (it re-reads them under the
        # run lock, so a double-click can't double-run them).
        run = create_pending_run(settings, task)
        app.config["RUN_EXECUTOR"].submit(
            execute_run, settings, task, run, slack=make_slack(settings), run_approved=True)
        log.info("running %d approved action(s) for task=%s", len(approved), name)
        flash(f"Running {len(approved)} approved action(s) now.", "ok")
        return redirect(url_for("run_detail", run_id=run.run_id))

    @app.route("/task/<name>/toggle", methods=["POST"])
    @webauth.login_required
    def toggle_task(name):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        db.set_task_enabled(settings.db_path, name, not task.enabled)
        log.info("task %s %s via dashboard", name, "paused" if task.enabled else "enabled")
        return redirect(url_for("task_detail", name=name))

    @app.route("/task/<name>/run", methods=["POST"])
    @webauth.login_required
    def run_now(name):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        # Create the run row now (so we have an id to show), then do the actual
        # work in the background and redirect immediately — no multi-minute wait,
        # no proxy timeout. The run page auto-refreshes until it finishes.
        run = create_pending_run(settings, task)
        slack = make_slack(settings)
        app.config["RUN_EXECUTOR"].submit(execute_run, settings, task, run, slack=slack)
        log.info("manual run of %s queued via dashboard (run=%s)", name, run.run_id)
        return redirect(url_for("run_detail", run_id=run.run_id))

    @app.route("/run/<run_id>")
    @webauth.login_required
    def run_detail(run_id):
        run = db.get_run(settings.db_path, run_id)
        if not run:
            abort(404)
        task = next((t for t in db.list_tasks(settings.db_path) if t.id == run.task_id), None)
        return render_template("run.html", active="home", run=run, task=task)

    # ---- settings ------------------------------------------------------
    @app.route("/settings")
    @webauth.login_required
    def settings_page():
        v = vault()
        secret_status = {n: v.exists(n) for n in SYSTEM_SECRETS}
        email = resolve.email_config(settings)
        email.pop("password", None)  # never send the password to the template
        return render_template(
            "settings.html", active="settings",
            status=resolve.status(settings), secret_status=secret_status,
            self_edits_enabled=appconfig.self_edits_enabled(settings.db_path, settings),
            max_rewrites=appconfig.max_prompt_rewrites_per_day(settings.db_path, settings),
            deliverable_retention=appconfig.deliverable_retention_per_task(settings.db_path, settings),
            catalog_retention_days=appconfig.catalog_retention_days(settings.db_path, settings),
            email=email, email_password_set=v.exists("email_password"),
            email_send_allowlist=", ".join(appconfig.email_send_allowlist(settings.db_path)),
        )

    @app.route("/settings/self-edits", methods=["POST"])
    @webauth.login_required
    def set_self_edits():
        appconfig.set_self_edits_enabled(settings.db_path, bool(request.form.get("self_edits_enabled")))
        raw = (request.form.get("max_rewrites") or "").strip()
        if raw:
            try:
                appconfig.set_max_prompt_rewrites_per_day(settings.db_path, int(raw))
            except ValueError:
                flash("Daily limit must be a whole number.", "error")
                return redirect(url_for("settings_page", _anchor="self-improvement"))
        flash("Self-improvement settings saved.", "ok")
        return redirect(url_for("settings_page", _anchor="self-improvement"))

    @app.route("/settings/storage", methods=["POST"])
    @webauth.login_required
    def set_storage():
        raw = (request.form.get("deliverable_retention") or "").strip()
        try:
            appconfig.set_deliverable_retention_per_task(settings.db_path, int(raw))
        except ValueError:
            flash("Deliverables to keep must be a whole number (0 = keep all).", "error")
            return redirect(url_for("settings_page", _anchor="storage"))
        craw = (request.form.get("catalog_retention_days") or "").strip()
        if craw:
            try:
                appconfig.set_catalog_retention_days(settings.db_path, int(craw))
            except ValueError:
                flash("Catalog retention must be a whole number of days (0 = keep forever).", "error")
                return redirect(url_for("settings_page", _anchor="storage"))
        flash("Storage settings saved.", "ok")
        return redirect(url_for("settings_page", _anchor="storage"))

    @app.route("/settings/safety", methods=["POST"])
    @webauth.login_required
    def set_safety():
        mode = request.form.get("safety_mode", "read_only")
        try:
            appconfig.set_safety_mode(settings.db_path, mode)
            log.warning("global safety mode set to %s via dashboard", mode)
            flash(f"Global safety mode is now {mode}.",
                  "warn" if mode == "read_write" else "ok")
        except ValueError:
            flash("Invalid safety mode.", "error")
        return redirect(url_for("settings_page", _anchor="safety"))

    @app.route("/settings/slack", methods=["POST"])
    @webauth.login_required
    def set_slack():
        appconfig.set(settings.db_path, "slack_enabled",
                      "1" if request.form.get("slack_enabled") else "0")
        channel = request.form.get("slack_channel", "").strip()
        if channel:
            appconfig.set(settings.db_path, "slack_channel", channel)
        flash("Slack settings saved.", "ok")
        return redirect(url_for("settings_page", _anchor="slack"))

    @app.route("/settings/email", methods=["POST"])
    @webauth.login_required
    def set_email():
        appconfig.set(settings.db_path, "email_enabled",
                      "1" if request.form.get("email_enabled") else "0")
        port_raw = request.form.get("email_smtp_port", "").strip()
        if port_raw:
            try:
                int(port_raw)
            except ValueError:
                flash("SMTP port must be a number.", "error")
                return redirect(url_for("settings_page", _anchor="email"))
        for key in ("email_to", "email_smtp_host", "email_smtp_port", "email_smtp_user", "email_from"):
            val = request.form.get(key, "").strip()
            if val:
                appconfig.set(settings.db_path, key, val)
        pw = request.form.get("email_password", "").strip()
        if pw:
            vault().set("email_password", "system", {"value": pw})
        flash("Email settings saved.", "ok")
        return redirect(url_for("settings_page", _anchor="email"))

    @app.route("/settings/email-allowlist", methods=["POST"])
    @webauth.login_required
    def set_email_allowlist():
        appconfig.set_email_send_allowlist(settings.db_path,
                                           request.form.get("email_send_allowlist", ""))
        flash("Email recipient allowlist saved. (email_send tasks may only email these.)", "ok")
        return redirect(url_for("settings_page", _anchor="email"))

    @app.route("/settings/secret", methods=["POST"])
    @webauth.login_required
    def set_system_secret():
        name = request.form.get("name", "")
        value = request.form.get("value", "").strip()
        if name not in SYSTEM_SECRETS:
            flash("Unknown system secret.", "error")
        elif not value:
            flash("No value provided.", "error")
        else:
            vault().set(name, "system", {"value": value})
            log.info("system secret %s updated via dashboard (value not logged)", name)
            flash(f"{name} saved.", "ok")
        return redirect(url_for("settings_page", _anchor="tokens"))

    @app.route("/settings/secret/<name>/delete", methods=["POST"])
    @webauth.login_required
    def delete_system_secret(name):
        if name in SYSTEM_SECRETS:
            vault().delete(name)
            flash(f"{name} cleared (falls back to the .env value, if any).", "ok")
        return redirect(url_for("settings_page", _anchor="tokens"))

    # ---- secrets (site logins, ssh keys) -------------------------------
    @app.route("/secrets")
    @webauth.login_required
    def secrets_page():
        rows = [s for s in vault().list_status() if s["kind"] in USER_SECRET_KINDS]
        return render_template("secrets.html", active="secrets", secrets=rows,
                               kinds=USER_SECRET_KINDS)

    @app.route("/secrets/new", methods=["POST"])
    @webauth.login_required
    def new_secret():
        name = request.form.get("name", "").strip()
        kind = request.form.get("kind", "")
        if not _valid_name(name) or kind not in USER_SECRET_KINDS:
            flash("A valid name (letters, digits, . _ -) and a valid kind are required.", "error")
            return redirect(url_for("secrets_page"))
        value, meta = _secret_value_from_form(kind, request.form)
        if value is None:
            flash("Please fill in the secret's fields.", "error")
            return redirect(url_for("secrets_page"))
        try:
            vault().set(name, kind, value, meta=meta)
            flash(f"Secret {name!r} saved.", "ok")
        except VaultError as exc:
            flash(str(exc), "error")
        return redirect(url_for("secrets_page"))

    @app.route("/secrets/<name>/delete", methods=["POST"])
    @webauth.login_required
    def delete_secret(name):
        vault().delete(name)
        db.delete_secret_bindings(settings.db_path, name)  # no dangling task bindings
        flash(f"Secret {name!r} deleted.", "ok")
        return redirect(url_for("secrets_page"))

    # ---- sessions / authenticate (noVNC) -------------------------------
    @app.route("/sessions")
    @webauth.login_required
    def sessions_page():
        health = db.list_sessions(settings.db_path)
        hidden = appconfig.hidden_logins(settings.db_path)
        logins = sessions.merge_logins(
            sessions.login_domains(settings.profile_dir), health, hidden)
        return render_template(
            "sessions.html", active="sessions", login=launcher.status(),
            logins=[r for r in logins if not r.hidden],
            hidden_logins=[r for r in logins if r.hidden])

    @app.route("/sessions/authenticate", methods=["POST"])
    @webauth.login_required
    def authenticate():
        url = request.form.get("url", "").strip() or "about:blank"
        # Chromium treats any --prefixed argv as a switch regardless of position, so
        # a hostile value (--proxy-server=…, --load-extension=…) must never reach it.
        if not re.match(r"^(https?://|about:)", url, re.IGNORECASE):
            flash("Enter an http(s):// URL to open for login.", "error")
            return redirect(url_for("sessions_page"))
        res = launcher.start(url)
        flash(res.get("error") or f"Interactive login started for {url}.",
              "error" if not res.get("ok") else "ok")
        return redirect(url_for("sessions_page"))

    @app.route("/sessions/stop", methods=["POST"])
    @webauth.login_required
    def stop_authenticate():
        launcher.stop()
        flash("Interactive login stopped.", "ok")
        return redirect(url_for("sessions_page"))

    @app.route("/sessions/logins/<domain>/verify", methods=["POST"])
    @webauth.login_required
    def verify_login_route(domain):
        # On-demand "does this saved login still work?" — drives the real browser in
        # the background (serialized by the run lock) and updates the login's health.
        dom = sessions.domain_key(domain)
        if not dom:
            return jsonify({"ok": False, "message": "invalid domain"})
        if launcher.is_running():
            return jsonify({"ok": False,
                            "message": "an interactive login is running — stop it first"})
        if verifier.is_running(dom):
            return jsonify({"ok": True, "running": True})
        verifier.start(dom)

        def _job():
            try:
                res = verify_login(settings, dom)
                verifier.finish(dom, res.get("state", "error"), res.get("message", ""))
            except Exception:  # pragma: no cover - background safety net
                log.exception("verify login failed for %s", dom)
                verifier.finish(dom, "error", "verification failed")

        app.config["RUN_EXECUTOR"].submit(_job)
        log.info("verify login queued for %s", dom)
        return jsonify({"ok": True, "running": True})

    @app.route("/sessions/logins/<domain>/relogin", methods=["POST"])
    @webauth.login_required
    def relogin_login(domain):
        # Re-seed a login: open the interactive noVNC browser at that site so you can sign
        # in again. This is the repair for an expired/unhealthy session that Verify flags —
        # Verify diagnoses, Re-login fixes. The URL is built from the validated domain key
        # (never trusted form input) so a hostile value can't reach Chromium as a switch.
        dom = sessions.domain_key(domain)
        if not dom:
            flash("Invalid domain.", "error")
            return redirect(url_for("sessions_page"))
        if verifier.is_running(dom):
            flash("A verification is running for this login — try Re-login in a moment.", "error")
            return redirect(url_for("sessions_page"))
        res = launcher.start(f"https://{dom}/")
        flash(res.get("error") or f"Interactive login started for {dom} — sign in, then Stop login.",
              "error" if not res.get("ok") else "ok")
        return redirect(url_for("sessions_page"))

    @app.route("/sessions/logins/<domain>/hide", methods=["POST"])
    @webauth.login_required
    def hide_login(domain):
        dom = sessions.domain_key(domain)
        if dom:
            appconfig.add_hidden_login(settings.db_path, dom)
            flash(f"Hid {dom} from the Logins list.", "ok")
        return redirect(url_for("sessions_page"))

    @app.route("/sessions/logins/<domain>/unhide", methods=["POST"])
    @webauth.login_required
    def unhide_login(domain):
        dom = sessions.domain_key(domain)
        if dom:
            appconfig.remove_hidden_login(settings.db_path, dom)
            flash(f"{dom} is shown again.", "ok")
        return redirect(url_for("sessions_page"))

    @app.route("/sessions/logins/<domain>/forget", methods=["POST"])
    @webauth.login_required
    def forget_login_route(domain):
        # Destructive: clears the domain's cookies from the browser profile (logs you
        # out of that site) + drops its health row. Refused while a browser is active.
        dom = sessions.domain_key(domain)
        if not dom:
            flash("Invalid domain.", "error")
            return redirect(url_for("sessions_page"))
        if launcher.is_running():
            flash("Stop the interactive login before forgetting a login.", "error")
            return redirect(url_for("sessions_page"))
        try:
            n = forget_login(settings, dom)
        except RunLockBusy:
            flash("A run is in progress — try Forget again in a moment.", "error")
            return redirect(url_for("sessions_page"))
        appconfig.remove_hidden_login(settings.db_path, dom)  # nothing left to hide
        flash(f"Forgot {dom} — cleared {n} cookie(s).", "ok")
        return redirect(url_for("sessions_page"))

    @app.route("/sessions/logins/status")
    @webauth.login_required
    def logins_status():
        health = db.list_sessions(settings.db_path)
        hidden = appconfig.hidden_logins(settings.db_path)
        logins = sessions.merge_logins(
            sessions.login_domains(settings.profile_dir), health, hidden)
        v = verifier.snapshot()
        rows = []
        for r in logins:
            vs = v.get(r.domain, {})
            rows.append({
                "domain": r.domain, "status": r.status, "last_checked": r.last_checked,
                "verifying": bool(vs.get("running")),
                "verify_result": vs.get("result", ""), "verify_message": vs.get("message", ""),
            })
        return jsonify({"logins": rows})

    # ---- assets (reference documents the agent uses) -------------------
    @app.route("/assets")
    @webauth.login_required
    def assets_page():
        return render_template("assets.html", active="assets",
                               assets=db.list_assets(settings.db_path))

    @app.route("/assets/save", methods=["POST"])
    @webauth.login_required
    def save_asset():
        from .models import Asset
        name = request.form.get("name", "").strip()
        content = request.form.get("content", "")
        kind = request.form.get("kind", "document").strip() or "document"
        if not _valid_name(name):
            flash("A valid asset name is required (letters, digits, . _ -).", "error")
        else:
            db.upsert_asset(settings.db_path, Asset(name=name, kind=kind, content=content))
            flash(f"Asset {name!r} saved.", "ok")
        return redirect(url_for("assets_page"))

    @app.route("/assets/upload", methods=["POST"])
    @webauth.login_required
    def upload_asset():
        # Drag-drop / file-picker upload. Text files are stored as text; binaries
        # (docx/pdf/xlsx/…) keep their bytes (base64) AND get their text extracted so
        # the text-only agent can read them. Not secret — plain reference material.
        import base64
        from . import extract
        from .models import Asset
        files = request.files.getlist("files")
        saved, skipped = 0, []
        for f in files:
            if not f or not f.filename:
                continue
            data = f.read()
            if not data:
                continue
            if len(data) > 15_000_000:  # 15 MB guard
                skipped.append(f"{f.filename} (too large)")
                continue
            name = _asset_name_from_filename(f.filename)
            if not name:
                skipped.append(f.filename)
                continue
            ctype = extract.guess_content_type(f.filename)
            if extract.is_text_file(f.filename):
                asset = Asset(name=name, kind="document",
                              content=data.decode("utf-8", errors="replace"),
                              content_type=ctype, blob="")
            else:
                text = extract.extract_text(f.filename, data)
                asset = Asset(name=name, kind="document", content=text, content_type=ctype,
                              blob=base64.b64encode(data).decode("ascii"),
                              meta={"filename": f.filename, "bytes": len(data)})
            db.upsert_asset(settings.db_path, asset)
            saved += 1
        if saved:
            flash(f"Uploaded {saved} file(s).", "ok")
        if skipped:
            flash("Skipped: " + ", ".join(skipped), "error")
        if not saved and not skipped:
            flash("No files received.", "error")
        return redirect(url_for("assets_page"))

    @app.route("/assets/<name>/download")
    @webauth.login_required
    def download_asset(name):
        import base64
        a = db.get_asset(settings.db_path, name)
        if not a:
            abort(404)
        safe = notify._safe_filename(a.meta.get("filename", name) if a.meta else name)
        if a.blob:                                   # original binary, verbatim
            body = base64.b64decode(a.blob)
            mimetype = a.content_type or "application/octet-stream"
        else:                                        # text asset
            body = a.content
            mimetype = "text/plain; charset=utf-8"
        return Response(body, mimetype=mimetype, headers={
            "Content-Disposition": f'attachment; filename="{safe}"',
            "X-Content-Type-Options": "nosniff"})

    @app.route("/assets/<name>/delete", methods=["POST"])
    @webauth.login_required
    def delete_asset(name):
        db.delete_asset(settings.db_path, name)
        flash(f"Asset {name!r} deleted.", "ok")
        return redirect(url_for("assets_page"))

    @app.route("/task/<name>/assets", methods=["POST"])
    @webauth.login_required
    def bind_assets(name):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        db.set_task_assets(settings.db_path, task.id, request.form.getlist("asset_names"))
        flash("Asset binding updated.", "ok")
        return redirect(url_for("task_detail", name=name))

    # ---- chat about a task ---------------------------------------------
    @app.route("/task/<name>/chat", methods=["POST"])
    @webauth.login_required
    def task_chat(name):
        from . import chat as chat_mod
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        message = request.form.get("message", "").strip()
        if message:
            chat_mod.send(settings, task, message)
        return redirect(url_for("task_detail", name=name) + "#chat")

    @app.route("/task/<name>/chat/clear", methods=["POST"])
    @webauth.login_required
    def clear_task_chat(name):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        db.clear_chat(settings.db_path, task.id)
        return redirect(url_for("task_detail", name=name) + "#chat")

    # ---- MCP servers ---------------------------------------------------
    @app.route("/mcp")
    @webauth.login_required
    def mcp_page():
        servers = db.list_mcp_servers(settings.db_path)
        secret_set = {s.name: vault().exists(f"mcp:{s.name}") for s in servers}
        # for oauth2 servers: has the interactive Connect been completed (refresh token stored)?
        connected_set = {s.name: bool((vault().get(f"mcp:{s.name}") or {}).get("refresh_token"))
                         for s in servers}
        return render_template("mcp.html", active="mcp", servers=servers, secret_set=secret_set,
                               connected_set=connected_set,
                               oauth_redirect_uri=settings.oauth_redirect_uri())

    @app.route("/mcp/save", methods=["POST"])
    @webauth.login_required
    def save_mcp():
        name = (request.form.get("name") or "").strip()
        url = (request.form.get("url") or "").strip()
        mode = request.form.get("mode", "write")
        auth_kind = request.form.get("auth_kind", "none")
        if not url or not _valid_name(name):
            flash("A URL and a valid name (letters, digits, . _ -) are required.", "error")
            return redirect(url_for("mcp_page"))
        if mode not in ("read", "write"):
            mode = "write"
        if auth_kind not in ("none", "bearer", "m2m", "oauth2", "oauth_dcr"):
            auth_kind = "none"
        existing = db.get_mcp_server(settings.db_path, name)
        auth = {
            "token_endpoint": (request.form.get("token_endpoint") or "").strip(),
            "client_id": (request.form.get("client_id") or "").strip(),
            "username": (request.form.get("username") or "").strip(),
            "scope": (request.form.get("scope") or "openid").strip() or "openid",
            # oauth2 also needs where to send the owner for consent + any provider-specific
            # authorize params (e.g. "access_type=offline&prompt=consent" for Google).
            "authorize_endpoint": (request.form.get("authorize_endpoint") or "").strip(),
            "authorize_params": (request.form.get("authorize_params") or "").strip(),
        }
        server = McpServer(name=name, url=url, mode=mode, auth_kind=auth_kind, auth=auth,
                           enabled=(request.form.get("enabled") == "on"),
                           tools=(existing.tools if existing else []))
        db.upsert_mcp_server(settings.db_path, server)
        # For oauth2 the "secret" field is the OAuth CLIENT SECRET. MERGE it into the vault
        # entry so re-saving the server never wipes a refresh token captured by Connect.
        secret = (request.form.get("secret") or "").strip()
        if secret:
            v = vault().get(f"mcp:{name}") or {}
            v["secret"] = secret
            vault().set(f"mcp:{name}", "mcp", v)
        # Optional RFC 7591 initial access token, for DCR endpoints that gate registration
        # behind a token (401 invalid_token otherwise). Open endpoints (Jira) need none.
        reg_token = (request.form.get("registration_token") or "").strip()
        if reg_token:
            v = vault().get(f"mcp:{name}") or {}
            v["registration_token"] = reg_token
            vault().set(f"mcp:{name}", "mcp", v)
        log.info("mcp server %s saved (mode=%s auth=%s)", name, mode, auth_kind)
        flash(f"MCP server {name!r} saved.", "ok")
        return redirect(url_for("mcp_page"))

    @app.route("/mcp/<name>/delete", methods=["POST"])
    @webauth.login_required
    def delete_mcp(name):
        db.delete_mcp_server(settings.db_path, name)
        if vault().exists(f"mcp:{name}"):
            vault().delete(f"mcp:{name}")
        flash(f"MCP server {name!r} deleted.", "ok")
        return redirect(url_for("mcp_page"))

    @app.route("/mcp/<name>/test", methods=["POST"])
    @webauth.login_required
    def test_mcp(name):
        server = db.get_mcp_server(settings.db_path, name)
        if not server:
            return jsonify({"ok": False, "message": "no such server"})
        ok, tools, message = mcp_runtime.discover_tools(settings, server)
        if ok:
            db.set_mcp_tools(settings.db_path, name, tools)
        return jsonify({"ok": ok, "message": message, "tools": tools})

    # ---- interactive OAuth for public MCP servers (Google/Jira/…) ----------------
    @app.route("/mcp/<name>/connect")
    @webauth.login_required
    def connect_mcp(name):
        """Start the OAuth consent flow. For oauth2 the endpoints/client are configured by
        the owner; for oauth_dcr they're auto-discovered and a client is dynamically
        registered on first Connect (MCP-spec flow). Then build the provider authorize URL
        (PKCE + CSRF state in the session) and redirect the owner's browser to consent."""
        import base64
        import hashlib
        import secrets as _secrets
        import urllib.parse
        server = db.get_mcp_server(settings.db_path, name)
        if not server or server.auth_kind not in ("oauth2", "oauth_dcr"):
            flash("That MCP server is not configured for OAuth.", "error")
            return redirect(url_for("mcp_page"))
        a = dict(server.auth or {})
        if server.auth_kind == "oauth_dcr":
            # 1) discover the auth server + endpoints from the MCP URL
            meta, msg = mcp_runtime.discover_oauth(server.url)
            if not meta:
                flash(f"Auto-discovery failed: {msg}", "error")
                return redirect(url_for("mcp_page"))
            a["authorize_endpoint"] = meta["authorization_endpoint"]
            a["token_endpoint"] = meta["token_endpoint"]
            # scope: owner override if set, else the server's advertised scopes; ensure
            # offline_access so we get a refresh token for unattended runs.
            scope = (a.get("scope") or "").strip() or " ".join(meta.get("scopes_supported", []))
            if "offline_access" not in scope.split():
                scope = (scope + " offline_access").strip()
            a["scope"] = scope
            # 2) dynamically register a client the first time (reuse it on Reconnect)
            v = vault().get(f"mcp:{name}") or {}
            if not a.get("client_id"):
                cid, csecret, rmsg = mcp_runtime.register_client(
                    meta.get("registration_endpoint", ""), settings.oauth_redirect_uri(),
                    "Understudy", scope,
                    initial_access_token=str(v.get("registration_token", "")))
                if not cid:
                    flash(f"Dynamic registration failed: {rmsg}", "error")
                    return redirect(url_for("mcp_page"))
                a["client_id"] = cid
                if csecret:
                    v["secret"] = csecret
                    vault().set(f"mcp:{name}", "mcp", v)
                log.info("mcp %s: dynamically registered client (%s)", name, rmsg)
            server.auth = a  # persist discovered endpoints + registered client_id
            db.upsert_mcp_server(settings.db_path, server)
        elif (server.auth_kind == "oauth2"
              and "offline_access" not in (a.get("scope") or "").split()
              and "access_type=offline" not in (a.get("authorize_params") or "")):
            # Manually-configured OIDC oauth2 (Authentik, …): Understudy needs a refresh
            # token for unattended runs, so request offline_access — the same guarantee the
            # oauth_dcr branch applies above. EXCEPTION: Google-style providers get their
            # refresh token from access_type=offline in the authorize params and REJECT
            # offline_access as a scope (invalid_scope), so skip it when that's set. Persist
            # so the stored scope matches what we actually send at Connect.
            a["scope"] = ((a.get("scope") or "").strip() + " offline_access").strip()
            server.auth = a
            db.upsert_mcp_server(settings.db_path, server)
        if not a.get("authorize_endpoint") or not a.get("client_id"):
            flash("Set the authorize URL and client ID (and save the client secret) first.", "error")
            return redirect(url_for("mcp_page"))
        # a manual oauth2 client must have a secret; a DCR client may be public (PKCE only).
        if server.auth_kind == "oauth2" and not (vault().get(f"mcp:{name}") or {}).get("secret"):
            flash("Save the OAuth client secret on the server first, then Connect.", "error")
            return redirect(url_for("mcp_page"))
        # PKCE (S256) + CSRF state, both stashed in the owner's session for the callback.
        verifier = _secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = _secrets.token_urlsafe(24)
        session["mcp_oauth"] = {"server": name, "state": state, "verifier": verifier}
        params = {
            "response_type": "code", "client_id": a["client_id"],
            "redirect_uri": settings.oauth_redirect_uri(), "scope": a.get("scope", ""),
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        }
        url = a["authorize_endpoint"] + "?" + urllib.parse.urlencode(params)
        if a.get("authorize_params"):  # provider-specific extras, verbatim
            url += "&" + a["authorize_params"].lstrip("&?")
        log.info("mcp %s: starting OAuth connect (redirect_uri=%s)", name, settings.oauth_redirect_uri())
        return redirect(url)

    @app.route("/oauth/callback")
    @webauth.login_required
    def oauth_callback():
        """Provider redirects the owner's browser here after consent. Validate the CSRF
        state, exchange the code for a refresh token (PKCE), and store it in the vault."""
        pending = session.pop("mcp_oauth", None)
        err = request.args.get("error")
        if err:
            flash(f"OAuth was declined or failed: {err}.", "error")
            return redirect(url_for("mcp_page"))
        code = request.args.get("code", "")
        state = request.args.get("state", "")
        if not pending or not state or state != pending.get("state"):
            flash("OAuth state check failed — please start Connect again.", "error")
            return redirect(url_for("mcp_page"))
        server = db.get_mcp_server(settings.db_path, pending["server"])
        if not server:
            flash("The MCP server no longer exists.", "error")
            return redirect(url_for("mcp_page"))
        v = vault().get(f"mcp:{server.name}") or {}
        rt, msg = mcp_runtime.exchange_code_for_tokens(
            server, code, pending["verifier"], settings.oauth_redirect_uri(),
            str(v.get("secret", "")))
        if not rt:
            log.warning("mcp %s: OAuth connect failed: %s", server.name, msg)
            flash(f"Couldn't connect {server.name!r}: {msg}", "error")
            return redirect(url_for("mcp_page"))
        v["refresh_token"] = rt
        vault().set(f"mcp:{server.name}", "mcp", v)   # merge — keep the client secret
        log.info("mcp %s: OAuth connected (refresh token stored)", server.name)
        flash(f"Connected {server.name!r} — it can now be bound to tasks.", "ok")
        return redirect(url_for("mcp_page"))

    @app.route("/task/<name>/mcp", methods=["POST"])
    @webauth.login_required
    def bind_mcp(name):
        task = db.get_task(settings.db_path, name)
        if not task:
            abort(404)
        db.set_task_mcp_servers(settings.db_path, task.id, request.form.getlist("mcp_names"))
        flash("MCP server binding updated.", "ok")
        return redirect(url_for("task_detail", name=name))

    return app


# --- form helpers -------------------------------------------------------
# Write capabilities offered in the task form, in build order, with short UI copy.
# Keys must be members of `safety.WRITE_CAPABILITIES`. They only take effect when the
# task is mode=write AND the global safety mode is read/write (two locks).
_WRITE_CAP_UI = [
    ("calendar_write", "Calendar", "Create/update/delete events (via a write-enabled calendar MCP server)."),
    ("sql_write", "SQL write", "INSERT/UPDATE/DELETE on a connected database (via a write-enabled SQL MCP server)."),
    ("email_send", "Email a third party", "Send email to someone other than you (beyond the send-to-self connector)."),
    ("web_write", "Web actions", "Click Send/Buy/Bid/Post/Confirm in the browser — but only on a "
     "run you approve. If the task must click just to READ something while planning, also tick "
     "Page interaction above."),
    ("slack_write", "Slack post", "Post/reply to arbitrary Slack channels as you (via a "
     "write-enabled Slack MCP server)."),
    ("file_write", "File write", "Write files to a permitted path."),
    ("ssh", "SSH", "Run allowlisted commands on a host (via a write-enabled SSH MCP server)."),
]


def _task_from_form(form, existing: Task | None = None) -> "tuple[Task | None, str]":
    # On edit the name is fixed (readonly) — keep the existing name and don't
    # re-validate it, so a task whose name predates validation stays editable.
    name = existing.name if existing else (form.get("name") or "").strip()
    prompt = (form.get("prompt") or "").strip()
    schedule = (form.get("schedule") or "").strip()
    mode_raw = (form.get("mode") or "read").strip()
    if not prompt or not schedule:
        return None, "A prompt and a schedule are both required."
    if existing is None and not _valid_name(name):
        return None, "A valid task name is required (letters, digits, . _ -)."
    try:
        mode = TaskMode(mode_raw)
    except ValueError:
        return None, f"Invalid mode {mode_raw!r}."
    try:
        from apscheduler.triggers.cron import CronTrigger
        CronTrigger.from_crontab(schedule)
    except Exception:
        return None, f"{schedule!r} is not a valid 5-field cron expression."
    allow_self_edits = bool(form.get("allow_self_edits"))
    max_self = (form.get("max_self_edits_per_day") or "").strip()
    if max_self == "":
        max_self_edits = None
    else:
        try:
            max_self_edits = max(0, int(max_self))
        except ValueError:
            return None, "Max self-edits per day must be a whole number (or blank to inherit)."
    # Gmail plus-tag for the Send Private Emails connector (sanitized so it's only ever
    # a +tag on the configured base address — can't become another recipient). Run
    # notifications are NOT tagged; only the connector's deliveries use this.
    private_email_tag = resolve.sanitize_email_tag(form.get("private_email_tag", ""))
    email_mode = form.get("email_mode", "inherit")
    if email_mode not in ("inherit", "always", "never"):
        email_mode = "inherit"
    slack_mode = form.get("slack_mode", "inherit")
    if slack_mode not in ("inherit", "never"):
        slack_mode = "inherit"
    # Attribute names to journal over time (sanitized to safe field chars; deduped,
    # order preserved). Empty = history off for this task.
    tracked_fields = []
    for raw in (form.get("tracked_fields", "") or "").split(","):
        f = re.sub(r"[^A-Za-z0-9_.\- ]", "", raw).strip().replace(" ", "_")
        if f and f not in tracked_fields:
            tracked_fields.append(f)
    # Persistent catalog ("tracked collection"): read-safe opt-in (its own checkbox,
    # accepted in any mode). The identity fields (for deterministic dedupe) must be among
    # the task's tracked fields, plus the special 'title'/'url' — anything else is dropped
    # so the key can never reference a field the agent won't report. Order preserved, deduped.
    catalog = bool(form.get("catalog"))
    allowed_identity = set(tracked_fields) | {"title", "url"}
    catalog_identity: list[str] = []
    for f in form.getlist("catalog_identity"):
        if f in allowed_identity and f not in catalog_identity:
            catalog_identity.append(f)
    # Capabilities: 'web' (base read) is always present; the owner may add write
    # capabilities via checkboxes. Only known write caps are accepted, and they only
    # DO anything when this task is mode=write AND the global mode is read/write.
    capabilities = ["web"]
    if mode == TaskMode.WRITE:  # a read task never holds write capabilities
        for cap in form.getlist("capabilities"):
            if safety.is_write_capability(cap) and cap not in capabilities:
                capabilities.append(cap)
    # web_interact is READ-SAFE (navigate-to-reveal, never commit) — a read OR write task
    # may opt in, so it's its own checkbox and accepted regardless of mode.
    if form.get("web_interact") and "web_interact" not in capabilities:
        capabilities.append("web_interact")
    # documents is READ-SAFE too: the compute sandbox is air-gapped (no network) and workspace-
    # only, so it can't affect the outside world. Opt-in in any mode, its own checkbox.
    if form.get("documents") and "documents" not in capabilities:
        capabilities.append("documents")
    # Per-task agent wall-clock budget (seconds). Blank = inherit the global default.
    # Bounded to a sane window so a typo can't wedge a run open for hours or kill it instantly.
    timeout_raw = (form.get("agent_timeout_s") or "").strip()
    if timeout_raw == "":
        agent_timeout_s = None
    else:
        try:
            agent_timeout_s = int(timeout_raw)
        except ValueError:
            return None, "Agent timeout must be a whole number of seconds (or blank to inherit)."
        if not (30 <= agent_timeout_s <= 7200):
            return None, "Agent timeout must be between 30 and 7200 seconds (or blank to inherit)."
    task = Task(
        name=name, prompt=prompt, schedule=schedule, mode=mode,
        capabilities=capabilities,
        enabled=(existing.enabled if existing else True),
        allow_self_edits=allow_self_edits,
        max_self_edits_per_day=max_self_edits,
        private_email_tag=private_email_tag,
        email_mode=email_mode,
        slack_mode=slack_mode,
        allow_private_email=bool(form.get("allow_private_email")),
        tracked_fields=tracked_fields,
        catalog=catalog,
        catalog_identity=catalog_identity,
        agent_timeout_s=agent_timeout_s,
        id=(existing.id if existing else None),
    )
    return task, ""


def _task_to_form(task: Task) -> dict:
    return {"name": task.name, "prompt": task.prompt, "schedule": task.schedule,
            "mode": task.mode.value,
            "capabilities": list(task.capabilities),
            "allow_self_edits": task.allow_self_edits,
            "private_email_tag": task.private_email_tag,
            "email_mode": task.email_mode,
            "slack_mode": task.slack_mode,
            "allow_private_email": task.allow_private_email,
            "tracked_fields": ", ".join(task.tracked_fields),
            "catalog": task.catalog,
            "catalog_identity": list(task.catalog_identity),
            "max_self_edits_per_day": ("" if task.max_self_edits_per_day is None
                                       else task.max_self_edits_per_day),
            "agent_timeout_s": ("" if task.agent_timeout_s is None
                                else task.agent_timeout_s)}


def _secret_value_from_form(kind: str, form) -> "tuple[dict | None, dict]":
    """Build the secret payload and non-secret display meta for a given kind."""
    if kind == "site_login":
        u, p = form.get("username", "").strip(), form.get("password", "")
        if not u or not p:
            return None, {}
        return {"username": u, "password": p}, {"username": u}
    if kind == "ssh_key":
        key = form.get("private_key", "")
        if not key.strip():
            return None, {}
        return {"private_key": key, "passphrase": form.get("passphrase", "")}, \
               {"has_passphrase": bool(form.get("passphrase"))}
    if kind == "totp":
        seed = form.get("secret", "").strip()
        if not seed:
            return None, {}
        return {"secret": seed}, {}
    # api_key and any other single-value kind
    val = form.get("value", "").strip()
    if not val:
        return None, {}
    return {"value": val}, {}


def serve(settings: Settings) -> None:  # pragma: no cover - starts the blocking WSGI server
    app = create_app(settings)
    log.info("dashboard on http://%s:%s (localhost-only; use an SSH tunnel)",
             settings.web_host, settings.web_port)
    app.run(host=settings.web_host, port=settings.web_port)

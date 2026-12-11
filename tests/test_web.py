import pytest

from understudy import appconfig, db
from understudy.models import Run, RunStatus
from understudy.web import create_app


@pytest.fixture
def app(settings, synced_task):
    # add a run so the run view has something to show
    run = Run(task_id=synced_task.id, run_id="webrun01", status=RunStatus.OK, summary="ok")
    db.create_run(settings.db_path, run)
    run.detail = "AGENT TRANSCRIPT LINE\n{\"status\":\"ok\"}"
    run.finished_at = "2026-01-01T00:00:00Z"
    db.finish_run(settings.db_path, run)
    application = create_app(settings)
    application.config["TESTING"] = True
    return application


@pytest.fixture
def client(app, settings):
    """An authenticated client: password set, session logged in."""
    appconfig.set_password(settings.db_path, "supersecret")
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["auth"] = True
    return c


@pytest.fixture
def anon(app):
    """An unauthenticated client."""
    return app.test_client()


# --- auth ---------------------------------------------------------------
def test_first_run_redirects_to_setup(anon, settings):
    # no password set yet -> every guarded page bounces to /setup
    r = anon.get("/", follow_redirects=False)
    assert r.status_code == 302
    assert "/setup" in r.headers["Location"]


def test_setup_sets_password_and_logs_in(anon, settings):
    r = anon.post("/setup", data={"password": "longenough", "confirm": "longenough"},
                  follow_redirects=False)
    assert r.status_code == 302
    assert appconfig.password_is_set(settings.db_path)


def test_login_required_redirects_when_logged_out(anon, settings):
    appconfig.set_password(settings.db_path, "supersecret")
    r = anon.get("/", follow_redirects=False)
    assert r.status_code == 302
    assert "/login" in r.headers["Location"]


def test_login_with_correct_password(anon, settings):
    appconfig.set_password(settings.db_path, "supersecret")
    r = anon.post("/login", data={"password": "supersecret"}, follow_redirects=False)
    assert r.status_code == 302
    assert anon.get("/").status_code == 200


def test_login_with_wrong_password_stays(anon, settings):
    appconfig.set_password(settings.db_path, "supersecret")
    r = anon.post("/login", data={"password": "nope"})
    assert r.status_code == 200
    assert b"Wrong password" in r.data


# --- tasks --------------------------------------------------------------
def test_index_lists_tasks(client):
    r = client.get("/")
    assert r.status_code == 200
    assert b"ebay-messages" in r.data
    assert b"read only" in r.data  # mode pill


def test_task_detail(client):
    r = client.get("/task/ebay-messages")
    assert r.status_code == 200
    assert b"Prompt history" in r.data
    assert b"Bound credentials" in r.data


def test_run_detail_shows_transcript(client):
    r = client.get("/run/webrun01")
    assert r.status_code == 200
    assert b"AGENT TRANSCRIPT LINE" in r.data


def test_toggle_task(client, settings):
    client.post("/task/ebay-messages/toggle")
    assert db.get_task(settings.db_path, "ebay-messages").enabled is False


def test_missing_task_404(client):
    assert client.get("/task/nope").status_code == 404
    assert client.get("/run/nope").status_code == 404


def test_run_now_is_async(app, client, settings, synced_task):
    """Run now returns immediately with a PENDING run; execution is backgrounded."""
    submitted = []

    class FakeExecutor:
        def submit(self, fn, *a, **kw):
            submitted.append((fn, a, kw))  # capture, don't run (no real agent)

    app.config["RUN_EXECUTOR"] = FakeExecutor()
    r = client.post(f"/task/{synced_task.name}/run", follow_redirects=False)
    assert r.status_code == 302
    assert "/run/" in r.headers["Location"]
    assert len(submitted) == 1                       # work was handed off
    # the run row exists and is PENDING (not yet executed)
    runs = db.recent_runs(settings.db_path, limit=1, task_id=synced_task.id)
    from understudy.models import RunStatus
    assert runs and runs[0].status == RunStatus.PENDING


def test_run_page_auto_refreshes_while_pending(client, settings, synced_task):
    from understudy.models import Run, RunStatus
    db.create_run(settings.db_path, Run(task_id=synced_task.id, run_id="liverun",
                                        status=RunStatus.RUNNING))
    r = client.get("/run/liverun")
    assert b'http-equiv="refresh"' in r.data       # page polls while running
    assert b"refreshes every few seconds" in r.data


def test_run_page_static_when_finished(client):
    # webrun01 (from the app fixture) is OK/finished -> no auto-refresh
    r = client.get("/run/webrun01")
    assert b'http-equiv="refresh"' not in r.data


def test_new_task_creates(client, settings):
    r = client.post("/task/new", data={
        "name": "watch-apple", "prompt": "look for an apple watch",
        "schedule": "0 * * * *", "mode": "read",
    }, follow_redirects=False)
    assert r.status_code == 302
    t = db.get_task(settings.db_path, "watch-apple")
    assert t is not None and t.mode.value == "read"


def test_new_task_saves_write_capabilities(client, settings):
    """The capability checklist round-trips: 'web' base + only known write caps saved."""
    r = client.post("/task/new", data={
        "name": "cal-task", "prompt": "add events", "schedule": "0 7 * * *",
        "mode": "write",
        "capabilities": ["calendar_write", "sql_write", "bogus_cap"],
    }, follow_redirects=False)
    assert r.status_code == 302
    t = db.get_task(settings.db_path, "cal-task")
    assert t is not None
    assert "web" in t.capabilities
    assert "calendar_write" in t.capabilities and "sql_write" in t.capabilities
    assert "bogus_cap" not in t.capabilities  # unknown caps are rejected


def test_new_read_task_saves_web_interact_optin(client, settings):
    """web_interact is read-safe: a READ task can opt in via its own checkbox, and it
    persists (unlike write caps, which a read task never keeps)."""
    r = client.post("/task/new", data={
        "name": "slot-watch", "prompt": "check availability", "schedule": "*/30 * * * *",
        "mode": "read",
        "web_interact": "1",
        "capabilities": ["web_write"],   # a write cap on a read task must NOT stick
    }, follow_redirects=False)
    assert r.status_code == 302
    t = db.get_task(settings.db_path, "slot-watch")
    assert t is not None and t.mode.value == "read"
    assert "web_interact" in t.capabilities      # the read-safe opt-in stuck
    assert "web_write" not in t.capabilities      # the write cap did not


def test_new_read_task_saves_documents_optin(client, settings):
    """The document sandbox is a read-safe opt-in — a READ task can hold `documents`."""
    r = client.post("/task/new", data={
        "name": "resume-tailor", "prompt": "tailor my resume", "schedule": "0 7 * * *",
        "mode": "read", "documents": "1",
    }, follow_redirects=False)
    assert r.status_code == 302
    t = db.get_task(settings.db_path, "resume-tailor")
    assert t is not None and "documents" in t.capabilities


def test_new_task_get_renders_binding_checklists(client):
    r = client.get("/task/new")
    assert r.status_code == 200
    assert b"Resources this task can use" in r.data


def test_new_task_binds_resources_on_create(client, settings):
    """Binding checklists on the create form persist on save, so Save & run now is useful."""
    from understudy.models import Asset, McpServer
    db.upsert_asset(settings.db_path, Asset(name="resume", content="hi"))
    db.upsert_mcp_server(settings.db_path, McpServer(name="cal", url="https://x/mcp", mode="write"))
    r = client.post("/task/new", data={
        "name": "bound-task", "prompt": "p", "schedule": "0 * * * *", "mode": "write",
        "asset_names": ["resume"], "mcp_names": ["cal"],
    }, follow_redirects=False)
    assert r.status_code == 302
    t = db.get_task(settings.db_path, "bound-task")
    assert db.list_task_assets(settings.db_path, t.id) == ["resume"]
    assert db.list_task_mcp_servers(settings.db_path, t.id) == ["cal"]


def test_create_form_excludes_system_and_mcp_secrets(client, settings):
    """Only USER secrets are task-bindable — never system tokens or mcp:* auth secrets."""
    from understudy.vault import Vault
    v = Vault(settings)
    v.set("login", "api_key", {"value": "k"})          # user secret — bindable
    v.set("claude_token", "system", {"value": "sk"})   # system — NOT bindable
    v.set("mcp:foo", "mcp", {"secret": "s"})           # mcp auth — NOT bindable
    r = client.get("/task/new")
    assert b"login" in r.data
    assert b"claude_token" not in r.data
    # even if the form is tampered to include them, only the user secret persists
    client.post("/task/new", data={
        "name": "sec-task", "prompt": "p", "schedule": "0 * * * *", "mode": "read",
        "secret_names": ["login", "claude_token", "mcp:foo"],
    })
    t = db.get_task(settings.db_path, "sec-task")
    assert db.list_task_credentials(settings.db_path, t.id) == ["login"]


def test_assets_edit_button_onclick_is_well_formed(client, settings):
    """Regression (same class as the MCP Test button): the asset Edit onclick must be
    SINGLE-quoted around the tojson'd values, or the double-quoted attribute breaks on the
    emitted quotes and the button silently does nothing."""
    from understudy.models import Asset
    db.upsert_asset(settings.db_path, Asset(name="doc", content="hi", kind="text"))
    r = client.get("/assets")
    assert r.status_code == 200
    assert b"onclick='editAsset(" in r.data
    assert b'onclick="editAsset(' not in r.data


def test_mcp_test_button_onclick_is_well_formed(client, settings):
    """Regression: the Test button's onclick must be SINGLE-quoted around the tojson'd
    name — a double-quoted attribute breaks on the emitted quotes and the button silently
    does nothing (the bug that made 'Test' never fire)."""
    from understudy.models import McpServer
    db.upsert_mcp_server(settings.db_path, McpServer(name="cal", url="https://x/mcp", mode="write"))
    r = client.get("/mcp")
    assert r.status_code == 200
    assert b"onclick='testMcp(" in r.data          # single-quoted -> works
    assert b'onclick="testMcp(' not in r.data       # the broken double-quoted form is gone


def test_new_task_rejects_bad_cron(client, settings):
    r = client.post("/task/new", data={
        "name": "bad", "prompt": "x", "schedule": "not a cron", "mode": "read",
    })
    assert r.status_code == 200
    assert b"not a valid" in r.data
    assert db.get_task(settings.db_path, "bad") is None


def test_new_task_rejects_duplicate(client, settings):
    r = client.post("/task/new", data={
        "name": "ebay-messages", "prompt": "x", "schedule": "0 * * * *", "mode": "read",
    })
    assert r.status_code == 200
    assert b"already exists" in r.data


def test_edit_task_changes_prompt(client, settings):
    client.post("/task/ebay-messages/edit", data={
        "name": "ebay-messages", "prompt": "new improved prompt",
        "schedule": "0 * * * *", "mode": "read",
    })
    assert db.get_task(settings.db_path, "ebay-messages").prompt == "new improved prompt"


def test_delete_task(client, settings):
    client.post("/task/ebay-messages/delete")
    assert db.get_task(settings.db_path, "ebay-messages") is None


def test_delete_task_removes_its_folder(client, settings):
    tid = db.get_task(settings.db_path, "ebay-messages").id
    out = settings.tasks_dir / str(tid) / "out"
    out.mkdir(parents=True)
    (out / "file.txt").write_text("x")
    client.post("/task/ebay-messages/delete")
    assert not (settings.tasks_dir / str(tid)).exists()


def test_delete_task_refused_while_a_run_is_in_progress(client, settings):
    from understudy.runlock import run_lock
    with run_lock(settings):
        r = client.post("/task/ebay-messages/delete", follow_redirects=True)
    assert db.get_task(settings.db_path, "ebay-messages") is not None
    assert b"in progress" in r.data


# --- settings -----------------------------------------------------------
def test_set_safety_mode(client, settings):
    client.post("/settings/safety", data={"safety_mode": "read_write"})
    assert appconfig.safety_mode(settings.db_path, settings) == "read_write"


def test_settings_page_hides_secret_values(client, settings):
    r = client.get("/settings")
    assert r.status_code == 200
    assert settings.slack_bot_token.encode() not in r.data
    assert settings.claude_oauth_token.encode() not in r.data


def test_set_system_secret_into_vault(client, settings):
    from understudy.vault import Vault
    client.post("/settings/secret", data={"name": "claude_token", "value": "sk-ant-oat01-NEW"})
    assert Vault(settings).system_value("claude_token") == "sk-ant-oat01-NEW"


def test_slack_toggle(client, settings):
    client.post("/settings/slack", data={"slack_channel": "C0NEW"})  # unchecked -> disabled
    assert appconfig.slack_enabled(settings.db_path, settings) is False
    assert appconfig.get(settings.db_path, "slack_channel") == "C0NEW"


# --- secrets + binding --------------------------------------------------
def test_new_secret_and_bind(client, settings, synced_task):
    from understudy.vault import Vault
    client.post("/secrets/new", data={
        "name": "ebay-login", "kind": "site_login",
        "username": "me@example.com", "password": "s3cret",
    })
    v = Vault(settings)
    assert v.get("ebay-login") == {"username": "me@example.com", "password": "s3cret"}
    # the value never leaks onto the secrets page
    r = client.get("/secrets")
    assert b"s3cret" not in r.data
    assert b"ebay-login" in r.data
    # bind it to the task
    client.post(f"/task/{synced_task.name}/credentials", data={"secret_names": ["ebay-login"]})
    assert db.list_task_credentials(settings.db_path, synced_task.id) == ["ebay-login"]


def test_delete_secret(client, settings):
    from understudy.vault import Vault
    Vault(settings).set("tmp", "api_key", {"value": "x"})
    client.post("/secrets/tmp/delete")
    assert not Vault(settings).exists("tmp")


# --- self-adaptation ----------------------------------------------------
def test_new_task_saves_self_edit_settings(client, settings):
    client.post("/task/new", data={
        "name": "adaptive", "prompt": "watch", "schedule": "0 * * * *", "mode": "read",
        "allow_self_edits": "on", "max_self_edits_per_day": "2",
    })
    t = db.get_task(settings.db_path, "adaptive")
    assert t.allow_self_edits is True
    assert t.max_self_edits_per_day == 2


def test_new_task_blank_limit_inherits(client, settings):
    client.post("/task/new", data={
        "name": "adaptive2", "prompt": "watch", "schedule": "0 * * * *", "mode": "read",
        "allow_self_edits": "on", "max_self_edits_per_day": "",
    })
    assert db.get_task(settings.db_path, "adaptive2").max_self_edits_per_day is None


# --- per-task time budget -----------------------------------------------
def test_new_task_saves_agent_timeout(client, settings):
    client.post("/task/new", data={
        "name": "heavy", "prompt": "hunt", "schedule": "0 7 * * mon", "mode": "read",
        "agent_timeout_s": "1800",
    })
    assert db.get_task(settings.db_path, "heavy").agent_timeout_s == 1800


def test_new_task_blank_timeout_inherits(client, settings):
    client.post("/task/new", data={
        "name": "light", "prompt": "watch", "schedule": "0 * * * *", "mode": "read",
        "agent_timeout_s": "",
    })
    assert db.get_task(settings.db_path, "light").agent_timeout_s is None


def test_new_task_rejects_out_of_range_timeout(client, settings):
    for bad in ("5", "99999", "-1", "notanumber"):
        client.post("/task/new", data={
            "name": "bad", "prompt": "watch", "schedule": "0 * * * *", "mode": "read",
            "agent_timeout_s": bad,
        })
        assert db.get_task(settings.db_path, "bad") is None, f"{bad!r} should be rejected"


# --- per-task Slack mute --------------------------------------------------
def test_new_task_saves_slack_mode_never(client, settings):
    client.post("/task/new", data={
        "name": "quiet", "prompt": "watch", "schedule": "0 * * * *", "mode": "read",
        "slack_mode": "never",
    })
    assert db.get_task(settings.db_path, "quiet").slack_mode == "never"


def test_new_task_slack_mode_defaults_and_sanitizes(client, settings):
    client.post("/task/new", data={  # omitted → inherit
        "name": "d1", "prompt": "watch", "schedule": "0 * * * *", "mode": "read"})
    assert db.get_task(settings.db_path, "d1").slack_mode == "inherit"
    client.post("/task/new", data={  # garbage → inherit
        "name": "d2", "prompt": "watch", "schedule": "0 * * * *", "mode": "read",
        "slack_mode": "bogus"})
    assert db.get_task(settings.db_path, "d2").slack_mode == "inherit"


def test_approve_action_is_decision_only_no_run(app, client, settings, synced_task):
    """Approve just marks APPROVED — it must NOT kick a run (decouple from execution)."""
    from understudy.models import PendingAction, PendingActionStatus
    submitted = []
    app.config["RUN_EXECUTOR"] = type("E", (), {"submit": lambda self, *a, **k: submitted.append(1)})()
    aid = db.create_pending_action(settings.db_path, PendingAction(
        task_id=synced_task.id, run_id="plan1", capability="calendar_write", description="Add events"))
    page = client.get(f"/task/{synced_task.name}")
    assert b"awaiting your approval" in page.data
    client.post(f"/task/{synced_task.name}/action/{aid}/approve")
    assert db.get_pending_action(settings.db_path, aid).status == PendingActionStatus.APPROVED
    assert submitted == []  # nothing ran


def test_run_approved_kicks_one_execute_run(app, client, settings, synced_task):
    """'Run approved' hands off exactly one execute run (run_approved=True) for the batch."""
    from understudy.models import PendingAction, PendingActionStatus
    submitted = []
    app.config["RUN_EXECUTOR"] = type("E", (), {"submit": lambda self, *a, **k: submitted.append((a, k))})()
    for d in ("A", "B"):
        aid = db.create_pending_action(settings.db_path, PendingAction(
            task_id=synced_task.id, run_id="plan1", capability="calendar_write", description=d))
        db.decide_pending_action(settings.db_path, aid, PendingActionStatus.APPROVED)
    r = client.post(f"/task/{synced_task.name}/actions/run", follow_redirects=False)
    assert r.status_code == 302 and "/run/" in r.headers["Location"]
    assert len(submitted) == 1
    _a, kw = submitted[0]
    assert kw.get("run_approved") is True


def test_run_approved_with_none_approved_warns_no_run(app, client, settings, synced_task):
    submitted = []
    app.config["RUN_EXECUTOR"] = type("E", (), {"submit": lambda self, *a, **k: submitted.append(1)})()
    r = client.post(f"/task/{synced_task.name}/actions/run", follow_redirects=False)
    assert r.status_code == 302 and "/run/" not in r.headers["Location"]  # back to task page
    assert submitted == []


def test_approve_all_and_decline_all(client, settings, synced_task):
    from understudy.models import PendingAction, PendingActionStatus
    ids = [db.create_pending_action(settings.db_path, PendingAction(
        task_id=synced_task.id, run_id="p", capability="web_write", description=d))
        for d in ("x", "y", "z")]
    client.post(f"/task/{synced_task.name}/actions/approve_all")
    assert all(db.get_pending_action(settings.db_path, i).status == PendingActionStatus.APPROVED for i in ids)
    # decline_all only touches still-PENDING; approved ones are untouched
    client.post(f"/task/{synced_task.name}/actions/decline_all")
    assert all(db.get_pending_action(settings.db_path, i).status == PendingActionStatus.APPROVED for i in ids)


def test_decline_action_works_from_pending_and_approved(client, settings, synced_task):
    from understudy.models import PendingAction, PendingActionStatus
    aid = db.create_pending_action(settings.db_path, PendingAction(
        task_id=synced_task.id, run_id="p", capability="web_write", description="Buy"))
    db.decide_pending_action(settings.db_path, aid, PendingActionStatus.APPROVED)  # approve first
    client.post(f"/task/{synced_task.name}/action/{aid}/decline")  # then un-approve
    assert db.get_pending_action(settings.db_path, aid).status == PendingActionStatus.DECLINED


def test_dashboard_responses_are_no_store(client):
    """Dynamic dashboard pages must not be browser-cached (stale approvals/MCP/run state)."""
    assert client.get("/").headers.get("Cache-Control") == "no-store"


def test_main_page_shows_pending_approval_badge(client, settings, synced_task):
    from understudy.models import PendingAction
    db.create_pending_action(settings.db_path, PendingAction(
        task_id=synced_task.id, run_id="p", capability="web_write", description="Buy"))
    page = client.get("/")
    assert b"await your approval" in page.data  # global banner
    assert b"to approve" in page.data           # per-task badge


def test_accept_proposal_applies_it(client, settings, synced_task):
    from understudy.models import PromptProposal, ProposalStatus
    pid = db.create_proposal(settings.db_path, PromptProposal(
        task_id=synced_task.id, run_id="r1", proposed_prompt="accepted prompt", reason="x"))
    client.post(f"/task/{synced_task.name}/proposal/{pid}/accept")
    assert db.get_task(settings.db_path, synced_task.name).prompt == "accepted prompt"
    assert db.get_proposal(settings.db_path, pid).status == ProposalStatus.ACCEPTED


def test_decline_proposal_leaves_prompt(client, settings, synced_task):
    from understudy.models import PromptProposal, ProposalStatus
    before = db.get_task(settings.db_path, synced_task.name).prompt
    pid = db.create_proposal(settings.db_path, PromptProposal(
        task_id=synced_task.id, run_id="r1", proposed_prompt="rejected"))
    client.post(f"/task/{synced_task.name}/proposal/{pid}/decline")
    assert db.get_task(settings.db_path, synced_task.name).prompt == before
    assert db.get_proposal(settings.db_path, pid).status == ProposalStatus.DECLINED


def test_pending_proposal_shows_on_task_page(client, settings, synced_task):
    from understudy.models import PromptProposal
    db.create_proposal(settings.db_path, PromptProposal(
        task_id=synced_task.id, run_id="r1", proposed_prompt="SHOWN PROPOSAL", reason="why"))
    r = client.get(f"/task/{synced_task.name}")
    assert b"SHOWN PROPOSAL" in r.data
    assert b"Proposed prompt changes" in r.data


def test_settings_self_edits_toggle(client, settings):
    client.post("/settings/self-edits", data={"self_edits_enabled": "on", "max_rewrites": "7"})
    assert appconfig.self_edits_enabled(settings.db_path, settings) is True
    assert appconfig.max_prompt_rewrites_per_day(settings.db_path, settings) == 7
    # unchecking disables
    client.post("/settings/self-edits", data={"max_rewrites": "7"})
    assert appconfig.self_edits_enabled(settings.db_path, settings) is False


# --- assets -------------------------------------------------------------
def test_asset_save_bind_and_delete(client, settings, synced_task):
    client.post("/assets/save", data={"name": "resume", "kind": "document", "content": "# Me"})
    assert db.get_asset(settings.db_path, "resume").content == "# Me"
    # shows on the assets page (content not treated as secret)
    assert b"resume" in client.get("/assets").data
    # bind to a task
    client.post(f"/task/{synced_task.name}/assets", data={"asset_names": ["resume"]})
    assert db.list_task_assets(settings.db_path, synced_task.id) == ["resume"]
    # delete removes it and its bindings
    client.post("/assets/resume/delete")
    assert db.get_asset(settings.db_path, "resume") is None
    assert db.list_task_assets(settings.db_path, synced_task.id) == []


# --- email settings -----------------------------------------------------
def test_email_settings_save(client, settings):
    from understudy.vault import Vault
    client.post("/settings/email", data={
        "email_enabled": "on", "email_to": "me@example.com",
        "email_smtp_user": "me@example.com", "email_password": "app-pw",
    })
    from understudy import appconfig
    assert appconfig.get_bool(settings.db_path, "email_enabled", False) is True
    assert appconfig.get(settings.db_path, "email_to") == "me@example.com"
    assert Vault(settings).system_value("email_password") == "app-pw"


def test_settings_page_hides_email_password(client, settings):
    from understudy.vault import Vault
    Vault(settings).set("email_password", "system", {"value": "SECRET-APP-PW"})
    assert b"SECRET-APP-PW" not in client.get("/settings").data


# --- save & run ---------------------------------------------------------
def test_save_and_run_queues_a_run(app, client, settings):
    submitted = []

    class FakeExecutor:
        def submit(self, fn, *a, **kw):
            submitted.append(fn)

    app.config["RUN_EXECUTOR"] = FakeExecutor()
    r = client.post("/task/new", data={
        "name": "watcher", "prompt": "watch", "schedule": "0 * * * *", "mode": "read",
        "action": "save_run",
    }, follow_redirects=False)
    assert r.status_code == 302 and "/run/" in r.headers["Location"]
    assert len(submitted) == 1
    assert db.get_task(settings.db_path, "watcher") is not None


# --- chat route ---------------------------------------------------------
def test_chat_route_records(client, settings, synced_task, monkeypatch):
    import understudy.chat as chat_mod

    def fake_send(s, task, message, run_cli=None):
        db.add_chat_message(s.db_path, __import__("understudy.models", fromlist=["ChatMessage"]).ChatMessage(
            task_id=task.id, role="user", content=message))
        return "stubbed"

    monkeypatch.setattr(chat_mod, "send", fake_send)
    r = client.post(f"/task/{synced_task.name}/chat", data={"message": "hello"})
    assert r.status_code == 302
    assert any(m.content == "hello" for m in db.list_chat_messages(settings.db_path, synced_task.id))


# --- ledger display -----------------------------------------------------
def test_task_page_shows_watched_items(client, settings, synced_task):
    from understudy import ledger
    ledger.save_state(settings.db_path, synced_task.id,
                     [{"key": "i1", "title": "WATCHED-ITEM-X", "attributes": {"price": 9}}])
    r = client.get(f"/task/{synced_task.name}")
    assert b"WATCHED-ITEM-X" in r.data
    assert b"State" in r.data


# --- MCP servers --------------------------------------------------------
def test_mcp_save_bind_and_delete(client, settings, synced_task):
    from understudy.vault import Vault
    client.post("/mcp/save", data={
        "name": "memory-vault", "url": "https://mv/mcp", "mode": "read", "auth_kind": "m2m",
        "token_endpoint": "https://auth/token/", "client_id": "cid", "username": "svc",
        "scope": "openid", "secret": "APPPW", "enabled": "on",
    })
    s = db.get_mcp_server(settings.db_path, "memory-vault")
    assert s and s.mode == "read" and s.auth_kind == "m2m" and s.auth["client_id"] == "cid"
    assert Vault(settings).get("mcp:memory-vault") == {"secret": "APPPW"}
    # bind to a task
    client.post(f"/task/{synced_task.name}/mcp", data={"mcp_names": ["memory-vault"]})
    assert db.list_task_mcp_servers(settings.db_path, synced_task.id) == ["memory-vault"]
    # delete removes server + binding + vault secret
    client.post("/mcp/memory-vault/delete")
    assert db.get_mcp_server(settings.db_path, "memory-vault") is None
    assert db.list_task_mcp_servers(settings.db_path, synced_task.id) == []
    assert not Vault(settings).exists("mcp:memory-vault")


def test_mcp_page_hides_secret(client, settings):
    from understudy.vault import Vault
    db.upsert_mcp_server(settings.db_path, __import__("understudy.models", fromlist=["McpServer"]).McpServer(
        name="mv", url="https://mv/mcp", auth_kind="bearer"))
    Vault(settings).set("mcp:mv", "mcp", {"secret": "SUPERSECRETTOKEN"})
    assert b"SUPERSECRETTOKEN" not in client.get("/mcp").data


def test_mcp_test_route(client, settings, monkeypatch):
    from understudy.models import McpServer
    db.upsert_mcp_server(settings.db_path, McpServer(name="mv", url="https://mv/mcp", auth_kind="none"))
    import understudy.mcp_runtime as mr
    monkeypatch.setattr(mr, "discover_tools", lambda s, srv, **kw: (True, ["search_notes"], "connected (1 tools)"))
    r = client.post("/mcp/mv/test")
    d = r.get_json()
    assert d["ok"] is True and d["tools"] == ["search_notes"]
    # tools got cached on the server
    assert db.get_mcp_server(settings.db_path, "mv").tools == ["search_notes"]


# --- name validation (injection defense) --------------------------------
def test_mcp_rejects_unsafe_name(client, settings):
    client.post("/mcp/save", data={"name": "ev'il", "url": "https://x/mcp"})
    assert db.list_mcp_servers(settings.db_path) == []      # not created


def test_asset_rejects_unsafe_name(client, settings):
    client.post("/assets/save", data={"name": "<script>", "content": "x"})
    assert db.list_assets(settings.db_path) == []


def test_task_rejects_unsafe_name(client, settings):
    r = client.post("/task/new", data={"name": "bad/name", "prompt": "p",
                                       "schedule": "0 * * * *", "mode": "read"})
    assert r.status_code == 200 and b"valid task name" in r.data
    assert db.get_task(settings.db_path, "bad/name") is None


def test_valid_names_accepted(client, settings):
    client.post("/mcp/save", data={"name": "memory-vault.v2_1", "url": "https://x/mcp"})
    assert db.get_mcp_server(settings.db_path, "memory-vault.v2_1") is not None


def test_edit_legacy_named_task_still_saves(client, settings):
    """A task whose name predates validation (created via DAO) must stay editable."""
    from understudy.models import Task, TaskMode
    db.upsert_task(settings.db_path, Task(name="legacy name@v1", prompt="old",
                                          schedule="0 * * * *", mode=TaskMode.READ))
    r = client.post("/task/legacy name@v1/edit", data={
        "name": "legacy name@v1", "prompt": "updated", "schedule": "0 * * * *", "mode": "read"},
        follow_redirects=False)
    assert r.status_code == 302
    assert db.get_task(settings.db_path, "legacy name@v1").prompt == "updated"


# --- sessions -----------------------------------------------------------
def test_sessions_page_renders(client):
    r = client.get("/sessions")
    assert r.status_code == 200
    assert b"Interactive login" in r.data
    assert b"Logins" in r.data


def test_verify_login_route_queues_and_status(app, client, settings):
    """POST /verify queues a background check (executor stubbed) and marks the domain
    'verifying' in the status endpoint; no real agent runs."""
    submitted = []

    class FakeExecutor:
        def submit(self, fn, *a, **kw):
            submitted.append(fn)  # capture, don't run

    app.config["RUN_EXECUTOR"] = FakeExecutor()
    r = client.post("/sessions/logins/ebay.com/verify")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert len(submitted) == 1                      # work handed to the executor
    s = client.get("/sessions/logins/status")
    assert s.status_code == 200 and "logins" in s.get_json()
    # ebay.com may not have cookies in the test profile, but the verify marked it running
    assert app.config["VERIFIER"].is_running("ebay.com")


def test_relogin_route_launches_browser_for_domain(app, client, settings):
    """Re-login opens the interactive browser at the domain to re-seed an expired login.
    The URL is built server-side from the validated domain key (never trusted form input)."""
    started = []
    app.config["LAUNCHER"].start = lambda url: (started.append(url) or {"ok": True})
    r = client.post("/sessions/logins/ebay.com/relogin", follow_redirects=False)
    assert r.status_code == 302 and "/sessions" in r.headers["Location"]
    assert started == ["https://ebay.com/"]


def test_sessions_page_shows_seeded_login(client, settings):
    """A seeded-but-never-tasked cookie domain must appear as 'seeded' — the exact
    case that used to show an empty 'Session health' table (eBay)."""
    import sqlite3
    default = settings.profile_dir / "Default"
    default.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(default / "Cookies")
    con.execute("CREATE TABLE cookies "
                "(host_key TEXT, name TEXT, value TEXT, is_httponly INTEGER)")
    con.execute("INSERT INTO cookies VALUES('.ebay.com', 'sid', 'enc', 1)")
    con.commit()
    con.close()
    r = client.get("/sessions")
    assert b"ebay.com" in r.data and b"not verified" in r.data


def test_deliverable_download_is_safe_and_readable(client, settings, synced_task):
    """A produced document must be viewable in the UI (not only via email), served
    safely: text/plain (agent HTML can't execute), sanitized attachment filename."""
    from understudy.models import Deliverable
    did = db.create_deliverable(settings.db_path, Deliverable(
        task_id=synced_task.id, run_id="r1", name="../resume\n.md",
        content="# Resume\n<script>alert(1)</script>"))
    r = client.get(f"/deliverable/{did}")
    assert r.status_code == 200 and b"# Resume" in r.data
    assert "text/plain" in r.headers.get("Content-Type", "")
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    cd = r.headers.get("Content-Disposition", "")
    assert "attachment" in cd and "\n" not in cd and "../" not in cd
    assert client.get("/deliverable/999999").status_code == 404


# --- MCP "Enabled" toggle is functional (was inert: unchecked box couldn't disable) ---
def test_mcp_save_enabled_toggle(client, settings):
    from understudy import db as _db
    base = {"name": "srv", "url": "https://x/mcp", "auth_kind": "none", "mode": "read"}
    # unchecked checkbox sends NO 'enabled' field -> server must be disabled
    client.post("/mcp/save", data=base)
    assert _db.get_mcp_server(settings.db_path, "srv").enabled is False
    # checked checkbox sends enabled=on -> enabled
    client.post("/mcp/save", data={**base, "enabled": "on"})
    assert _db.get_mcp_server(settings.db_path, "srv").enabled is True


# --- /task/suggest must not 500 on a valid-but-non-object JSON body ---
def test_suggest_non_dict_json_body_no_500(client):
    r = client.post("/task/suggest", json=["not", "a", "dict"])
    assert r.status_code == 200          # coerced to empty draft, not AttributeError
    r2 = client.post("/task/suggest", json="a bare string")
    assert r2.status_code == 200


# --- interactive-login URL must be scheme-validated before reaching Chromium ---
def test_login_url_rejects_browser_flag_injection(client):
    r = client.post("/sessions/authenticate",
                    data={"url": "--proxy-server=evil.example:8080"},
                    follow_redirects=False)
    # rejected (redirect back with a flash) — never handed to the browser launcher
    assert r.status_code == 302 and "/sessions" in r.headers["Location"]


def test_credential_test_route_returns_json(client):
    # unknown kind -> ok:false JSON, not a 500; a real kind returns the {ok,message} shape
    r = client.post("/settings/test/bogus")
    assert r.status_code == 200 and r.is_json and r.get_json()["ok"] is False
    r2 = client.post("/settings/test/slack_app")
    assert set(r2.get_json().keys()) == {"ok", "message"}


def test_asset_upload_and_download(client, settings):
    """Upload a binary (.docx) + a text file; the binary's text is extracted for the
    agent, its bytes are kept for verbatim download; text files store no blob."""
    import io, docx
    d = docx.Document(); d.add_paragraph("RESUME-MARKER kubernetes terraform")
    buf = io.BytesIO(); d.save(buf); docx_bytes = buf.getvalue()
    r = client.post("/assets/upload", data={
        "files": [(io.BytesIO(docx_bytes), "master-resume.docx"),
                  (io.BytesIO(b"plain notes"), "notes.txt")]},
        content_type="multipart/form-data", follow_redirects=False)
    assert r.status_code == 302
    res = db.get_asset(settings.db_path, "master-resume.docx")
    assert res is not None and "RESUME-MARKER" in res.content and res.blob and res.is_binary
    assert db.get_asset(settings.db_path, "notes.txt").blob == ""       # text -> no blob
    # download returns the ORIGINAL bytes, as an attachment, nosniff
    dl = client.get("/assets/master-resume.docx/download")
    assert dl.data == docx_bytes
    assert "wordprocessing" in dl.headers.get("Content-Type", "")
    assert dl.headers.get("X-Content-Type-Options") == "nosniff"
    assert client.get("/assets/nope/download").status_code == 404


def test_old_assets_db_migrates_binary_columns(settings):
    import sqlite3
    from understudy.models import Asset
    # a pre-binary assets row (no content_type/blob columns) must upgrade cleanly
    conn = sqlite3.connect(str(settings.db_path))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(assets)")}
    conn.close()
    assert {"content_type", "blob"} <= cols          # migration added them
    db.upsert_asset(settings.db_path, Asset(name="a", content="x"))
    got = db.get_asset(settings.db_path, "a")
    assert got.content_type == "text/plain" and got.blob == "" and got.is_binary is False


def test_login_hide_unhide_forget_routes(client, settings):
    from understudy import appconfig
    client.post("/sessions/logins/yahoo.com/hide")
    assert "yahoo.com" in appconfig.hidden_logins(settings.db_path)
    client.post("/sessions/logins/yahoo.com/unhide")
    assert "yahoo.com" not in appconfig.hidden_logins(settings.db_path)
    # forget with no cookies present still succeeds (0 cleared) and redirects
    r = client.post("/sessions/logins/ebay.com/forget", follow_redirects=False)
    assert r.status_code == 302 and "/sessions" in r.headers["Location"]

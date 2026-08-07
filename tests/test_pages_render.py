"""Every dashboard page must render (no 500) even with rich, hostile-content data
present — the safety net before manual UI testing. Seeds a task with observations,
runs, a deliverable, a pending proposal, chat, bound assets + MCP, plus secrets and
a session, using unicode / markup / control-ish characters throughout."""
from __future__ import annotations

import pytest

from understudy import appconfig, db, ledger
from understudy.models import (Asset, ChatMessage, Deliverable, McpServer,
                               PromptProposal, Run, RunStatus, SessionHealth,
                               SessionState, Task, TaskMode)
from understudy.vault import Vault
from understudy.web import create_app

WEIRD = "🔥 <script>alert(1)</script> café ‮ & \"quotes\" 'apos'"


@pytest.fixture
def rich_app(settings):
    # a task with a bit of everything, weird content in every free-text field
    tid = db.upsert_task(settings.db_path, Task(
        name="watcher", prompt=f"watch for {WEIRD}", schedule="*/5 * * * *",
        mode=TaskMode.READ, allow_self_edits=True))
    t = db.get_task(settings.db_path, "watcher")
    ledger.save_state(settings.db_path, t.id, [
        {"key": "k1", "title": WEIRD, "url": "https://x/1", "attributes": {"price": "$5 <b>", "n": 1}},
        {"key": "k2", "title": "plain", "url": "javascript:alert(1)", "attributes": {}},
    ])
    ledger.save_state(settings.db_path, t.id, [{"key": "k1", "title": WEIRD}])  # k2 -> removed
    run = Run(task_id=t.id, run_id="run-weird-01", status=RunStatus.OK,
              summary=WEIRD, new_findings=2)
    db.create_run(settings.db_path, run)
    run.detail = f"AGENT TRANSCRIPT {WEIRD}\n{{\"status\":\"ok\"}}"
    run.error = ""
    run.finished_at = "2026-01-01T00:00:00Z"
    db.finish_run(settings.db_path, run)
    db.create_deliverable(settings.db_path, Deliverable(
        task_id=t.id, run_id=run.run_id, name=f"resume {WEIRD}.md", content="# hi\n" + WEIRD))
    db.create_proposal(settings.db_path, PromptProposal(
        task_id=t.id, run_id=run.run_id, proposed_prompt=f"better {WEIRD}", reason=WEIRD))
    db.add_chat_message(settings.db_path, ChatMessage(task_id=t.id, role="user", content=WEIRD))
    db.add_chat_message(settings.db_path, ChatMessage(task_id=t.id, role="assistant", content=WEIRD))
    db.upsert_asset(settings.db_path, Asset(name="resume-base", kind="text", content=WEIRD))
    db.set_task_assets(settings.db_path, t.id, ["resume-base"])
    db.upsert_mcp_server(settings.db_path, McpServer(
        name="memory-vault", url="https://mv/mcp", mode="write", auth_kind="m2m",
        enabled=False, auth={"token_endpoint": "https://a/t", "client_id": "c", "username": "u"}))
    db.set_task_mcp_servers(settings.db_path, t.id, ["memory-vault"])
    db.upsert_session(settings.db_path, SessionHealth(
        site="ebay.com", state=SessionState.LOGGED_OUT, note=WEIRD))
    v = Vault(settings)
    v.set("ebay_login", "site_login", {"username": "me", "password": "s3cret"}, meta={"label": WEIRD})
    v.set("mcp:memory-vault", "mcp", {"secret": "APPPW"})
    appconfig.set_password(settings.db_path, "supersecret")
    application = create_app(settings)
    application.config["TESTING"] = True
    return application, t, run


@pytest.fixture
def rc(rich_app):
    application, t, run = rich_app
    c = application.test_client()
    with c.session_transaction() as sess:
        sess["auth"] = True
    return c, t, run


def test_all_pages_render_without_500(rc, settings):
    c, t, run = rc
    pages = [
        "/", "/healthz", "/settings", "/secrets", "/sessions", "/assets", "/mcp",
        "/task/new", f"/task/{t.name}", f"/task/{t.name}/edit", f"/run/{run.run_id}",
    ]
    for p in pages:
        r = c.get(p)
        assert r.status_code < 500, f"{p} -> {r.status_code}"
        assert r.status_code in (200, 302), f"{p} -> {r.status_code}"


def test_weird_content_is_escaped_not_executed(rc):
    """The task page renders attacker/agent content escaped (no raw <script>)."""
    c, t, run = rc
    body = c.get(f"/task/{t.name}").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in body      # escaped by Jinja
    assert "&lt;script&gt;" in body or "\\u003c" in body  # present, but inert


def test_secret_plaintext_never_in_any_page(rc, settings):
    """The site-login password must not appear on any rendered page."""
    c, t, run = rc
    for p in ["/", "/secrets", "/settings", f"/task/{t.name}", "/sessions", "/mcp"]:
        assert "s3cret" not in c.get(p).get_data(as_text=True), f"secret leaked on {p}"


def test_missing_entities_404_not_500(rc):
    c, t, run = rc
    assert c.get("/task/does-not-exist").status_code == 404
    assert c.get("/run/nope").status_code == 404

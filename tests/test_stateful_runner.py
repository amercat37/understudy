"""Runner tests for the hybrid Model B path: the agent judges (outcome/changes),
the app persists state + notifies. Plus deliverables, could_not_check, notify fan-out.
"""
from __future__ import annotations

import json

from understudy import db, ledger
from understudy.models import (
    PendingAction,
    PendingActionStatus,
    RunStatus,
    Task,
    TaskMode,
)
from understudy.runner import create_pending_run, execute_run, run_task
from understudy.slack import SlackClient


def _cli(payload: dict):
    def cli(argv, env, timeout):
        return 0, json.dumps({"result": json.dumps(payload), "total_cost_usd": 0.0}), ""
    return cli


def _slack(settings):
    posts = []
    return SlackClient(settings, post_fn=lambda u, p, h: (posts.append(p) or (200, {"ok": True}))), posts


def _write_task(settings):
    t = Task(name="cal", prompt="add events", schedule="0 * * * *",
             mode=TaskMode.WRITE, capabilities=["web", "calendar_write"])
    db.upsert_task(settings.db_path, t)
    return db.get_task(settings.db_path, "cal")


def test_plan_run_stores_pending_actions_and_notifies(read_write_settings):
    """A write task's normal (plan) run has no write tools — it PROPOSES actions, which
    the app stores PENDING and notifies the owner about. Nothing is performed."""
    task = _write_task(read_write_settings)
    slack, posts = _slack(read_write_settings)
    payload = {"outcome": "no_change", "summary": "planned next steps",
               "pending_actions": [{"capability": "calendar_write",
                                    "description": "Add 3 events", "detail": "…",
                                    "irreversible": False}]}
    run_task(read_write_settings, task, run_cli=_cli(payload), slack=slack)
    pend = db.list_pending_actions(read_write_settings.db_path, task_id=task.id,
                                   status=PendingActionStatus.PENDING)
    assert len(pend) == 1
    assert pend[0].description == "Add 3 events" and pend[0].irreversible is False
    # the owner is told there is something to approve
    assert any("await your approval" in p.get("text", "") for p in posts)


def test_read_task_never_stores_pending_actions(read_write_settings, synced_task):
    """A read task ignores any pending_actions the agent emits (belt-and-suspenders)."""
    payload = {"outcome": "no_change", "summary": "s",
               "pending_actions": [{"capability": "web_write", "description": "Buy"}]}
    run_task(read_write_settings, synced_task, run_cli=_cli(payload), slack=None)
    assert db.list_pending_actions(read_write_settings.db_path, task_id=synced_task.id) == []


def _approved_action(settings, task, desc="Add 3 events"):
    a = PendingAction(task_id=task.id, run_id="plan1", capability="calendar_write", description=desc)
    a.id = db.create_pending_action(settings.db_path, a)
    db.decide_pending_action(settings.db_path, a.id, PendingActionStatus.APPROVED)
    return a.id


def test_run_approved_settles_all_approved_actions(read_write_settings):
    """A 'run approved' pass carries out ALL approved actions in one run and marks each DONE."""
    task = _write_task(read_write_settings)
    id1 = _approved_action(read_write_settings, task, "Add event A")
    id2 = _approved_action(read_write_settings, task, "Add event B")
    run = create_pending_run(read_write_settings, task)
    payload = {"outcome": "changes", "summary": "added", "changes": ["Added A and B"]}
    execute_run(read_write_settings, task, run, run_cli=_cli(payload), run_approved=True)
    for aid in (id1, id2):
        assert db.get_pending_action(read_write_settings.db_path, aid).status == PendingActionStatus.DONE


def test_run_approved_could_not_check_keeps_action_approved(read_write_settings):
    """Retryable: a run that couldn't ATTEMPT the action (site down / MCP unavailable)
    leaves it APPROVED so the owner can just click 'Run approved' again — not FAILED."""
    task = _write_task(read_write_settings)
    aid = _approved_action(read_write_settings, task, "Add event")
    run = create_pending_run(read_write_settings, task)
    execute_run(read_write_settings, task, run,
                run_cli=_cli({"outcome": "could_not_check", "note": "no tool"}), run_approved=True)
    assert db.get_pending_action(read_write_settings.db_path, aid).status == PendingActionStatus.APPROVED


def test_run_approved_error_marks_action_failed(read_write_settings):
    task = _write_task(read_write_settings)
    aid = _approved_action(read_write_settings, task, "Add event")
    run = create_pending_run(read_write_settings, task)
    execute_run(read_write_settings, task, run,
                run_cli=_cli({"outcome": "error"}), run_approved=True)
    assert db.get_pending_action(read_write_settings.db_path, aid).status == PendingActionStatus.FAILED


def _bind_write_server(settings, task, tools):
    from understudy.models import McpServer
    db.upsert_mcp_server(settings.db_path, McpServer(
        name="vault", url="https://x/mcp", mode="write", tools=tools))
    db.set_task_mcp_servers(settings.db_path, task.id, ["vault"])
    return db.get_task(settings.db_path, task.name)


def test_write_mcp_introspection_lists_tools_for_write_task(read_write_settings):
    from understudy.runner import _write_mcp_introspection
    task = _bind_write_server(read_write_settings, _write_task(read_write_settings),
                              ["search_notes", "get_note"])
    ctx = _write_mcp_introspection(read_write_settings, task)
    assert "APPROVAL-GATED TOOLS" in ctx and "vault: search_notes, get_note" in ctx


def test_write_mcp_introspection_empty_for_read_task(settings, synced_task):
    from understudy.runner import _write_mcp_introspection
    assert _write_mcp_introspection(settings, synced_task) == ""  # synced_task is read mode


def test_plan_pass_injects_introspection_but_execute_pass_does_not(read_write_settings):
    task = _bind_write_server(read_write_settings, _write_task(read_write_settings), ["search_notes"])

    captured = {}

    def cap_cli(payload):
        def cli(argv, env, timeout):
            captured["prompt"] = argv[2]  # claude_bin, -p, <prompt>, ...
            return 0, json.dumps({"result": json.dumps(payload), "total_cost_usd": 0.0}), ""
        return cli

    # plan pass -> the agent is told about the withheld write server so it can propose
    run_task(read_write_settings, task, run_cli=cap_cli({"outcome": "no_change"}), slack=None)
    assert "APPROVAL-GATED TOOLS" in captured["prompt"] and "vault: search_notes" in captured["prompt"]

    # execute (run-approved) pass -> tools are actually granted, so no introspection
    aid = _approved_action(read_write_settings, task, "do it")
    run = create_pending_run(read_write_settings, task)
    execute_run(read_write_settings, task, run,
                run_cli=cap_cli({"outcome": "changes", "changes": ["done"]}), run_approved=True)
    assert "APPROVAL-GATED TOOLS" not in captured["prompt"]
    assert db.get_pending_action(read_write_settings.db_path, aid).status == PendingActionStatus.DONE


def test_plan_run_dedupes_repeated_proposals(read_write_settings):
    """A scheduled write task (or repeat 'Run now') re-proposes the same action every run —
    it must not pile up duplicate pending approvals (dedup on capability+description, across
    still-open pending AND approved)."""
    task = _write_task(read_write_settings)
    payload = {"outcome": "no_change", "pending_actions": [
        {"capability": "calendar_write", "description": "Add event X", "irreversible": False}]}
    run_task(read_write_settings, task, run_cli=_cli(payload), slack=None)
    run_task(read_write_settings, task, run_cli=_cli(payload), slack=None)  # same proposal again
    pend = db.list_pending_actions(read_write_settings.db_path, task_id=task.id,
                                   status=PendingActionStatus.PENDING)
    assert len(pend) == 1  # not duplicated
    # approve it, then a re-proposal must not recreate it while it's approved-awaiting-run
    db.decide_pending_action(read_write_settings.db_path, pend[0].id, PendingActionStatus.APPROVED)
    run_task(read_write_settings, task, run_cli=_cli(payload), slack=None)
    assert db.list_pending_actions(read_write_settings.db_path, task_id=task.id,
                                   status=PendingActionStatus.PENDING) == []


def test_recipient_allowlist(settings):
    from understudy import appconfig
    appconfig.set_email_send_allowlist(settings.db_path, "bob@acme.com, widgets.io")
    A = appconfig.recipient_allowed
    assert A(settings.db_path, "bob@acme.com")        # exact
    assert A(settings.db_path, "anyone@widgets.io")   # whole domain
    assert not A(settings.db_path, "bob@evil.com")    # not listed
    assert not A(settings.db_path, "notanemail")      # malformed
    appconfig.set_email_send_allowlist(settings.db_path, "")
    assert not A(settings.db_path, "bob@acme.com")    # empty allowlist -> nothing allowed


def _configure_email(settings):
    from understudy import appconfig
    from understudy.vault import Vault
    for k, v in (("email_to", "me@x.com"), ("email_smtp_host", "smtp.x.com"),
                 ("email_smtp_user", "me@x.com")):
        appconfig.set(settings.db_path, k, v)
    Vault(settings).set("email_password", "system", {"value": "pw"})


def _mailer_task(settings):
    t = Task(name="mailer", prompt="p", schedule="0 * * * *", mode=TaskMode.WRITE,
             capabilities=["web", "email_send"])
    db.upsert_task(settings.db_path, t)
    return db.get_task(settings.db_path, "mailer")


def _approved_email(settings, task, to):
    from understudy.models import PendingAction
    a = PendingAction(task_id=task.id, run_id="p", capability="email_send",
                      description=f"Email {to}",
                      params={"to": to, "subject": "Hi", "body": "hello"})
    a.id = db.create_pending_action(settings.db_path, a)
    db.decide_pending_action(settings.db_path, a.id, PendingActionStatus.APPROVED)
    return a.id


def test_run_approved_email_send_sends_allowlisted_and_skips_agent(read_write_settings, monkeypatch):
    """An approved email to an allowlisted recipient is sent by the APP (no agent run) -> DONE."""
    import understudy.email_notify as en
    from understudy import appconfig
    _configure_email(read_write_settings)
    appconfig.set_email_send_allowlist(read_write_settings.db_path, "acme.com")
    sent = []
    monkeypatch.setattr(en, "_default_send", lambda host, port, user, pw, msg: sent.append(msg))
    task = _mailer_task(read_write_settings)
    aid = _approved_email(read_write_settings, task, "bob@acme.com")

    def boom(argv, env, timeout):
        raise AssertionError("agent must NOT run for an email-only approved batch")

    run = create_pending_run(read_write_settings, task)
    execute_run(read_write_settings, task, run, run_cli=boom, run_approved=True)
    assert db.get_pending_action(read_write_settings.db_path, aid).status == PendingActionStatus.DONE
    assert len(sent) == 1 and sent[0]["To"] == "bob@acme.com" and sent[0]["Subject"] == "Hi"


def test_run_approved_email_send_refuses_non_allowlisted(read_write_settings, monkeypatch):
    """A recipient NOT on the allowlist is refused — not sent — and the action -> FAILED."""
    import understudy.email_notify as en
    from understudy import appconfig
    _configure_email(read_write_settings)
    appconfig.set_email_send_allowlist(read_write_settings.db_path, "acme.com")
    sent = []
    monkeypatch.setattr(en, "_default_send", lambda *a: sent.append(1))
    task = _mailer_task(read_write_settings)
    aid = _approved_email(read_write_settings, task, "bob@evil.com")
    run = create_pending_run(read_write_settings, task)
    execute_run(read_write_settings, task, run, run_cli=lambda *a: (_ for _ in ()).throw(AssertionError()),
                run_approved=True)
    assert db.get_pending_action(read_write_settings.db_path, aid).status == PendingActionStatus.FAILED
    assert sent == []  # nothing sent


def test_run_approved_with_nothing_approved_is_a_noop(read_write_settings):
    """Double-run guard: if no APPROVED actions remain, the run is a harmless no-op —
    it grants no write tools and settles nothing."""
    task = _write_task(read_write_settings)
    run = create_pending_run(read_write_settings, task)
    # a plan-style payload; since it's a no-op run-approved, its pending_actions are ignored
    payload = {"outcome": "no_change", "summary": "nothing", "pending_actions": [
        {"capability": "web_write", "description": "should be ignored"}]}
    execute_run(read_write_settings, task, run, run_cli=_cli(payload), run_approved=True)
    assert db.list_pending_actions(read_write_settings.db_path, task_id=task.id) == []


def test_changes_persist_state_and_alert(settings, synced_task):
    slack, posts = _slack(settings)
    payload = {"outcome": "changes", "summary": "2 found",
               "changes": ["New: Watch A", "New: Watch B"],
               "state": [
                   {"key": "i1", "title": "Watch A", "url": "u1", "attributes": {"price": 95}},
                   {"key": "i2", "title": "Watch B", "url": "u2", "attributes": {"price": 50}},
               ]}
    run = run_task(settings, synced_task, run_cli=_cli(payload), slack=slack)
    assert run.status == RunStatus.OK and run.new_findings == 2
    stored = {o.item_key for o in ledger.load_state(settings.db_path, synced_task.id)}
    assert stored == {"i1", "i2"}
    assert any("Watch A" in (p.get("text") or "") for p in posts)


def _tracked_task(settings, fields):
    from understudy.models import Task, TaskMode
    db.upsert_task(settings.db_path, Task(name="tracked", prompt="watch", schedule="0 * * * *",
                                          mode=TaskMode.READ, tracked_fields=fields))
    return db.get_task(settings.db_path, "tracked")


def test_journal_written_on_successful_run(settings):
    """A successful observation run journals the tracked field for each item."""
    task = _tracked_task(settings, ["price"])
    payload = {"outcome": "changes", "changes": ["New: A"],
               "state": [{"key": "i1", "title": "A", "attributes": {"price": 199}}]}
    run_task(settings, task, run_cli=_cli(payload), slack=None)
    rows = db.list_field_history(settings.db_path, task.id, item_key="i1", field="price")
    assert [r.value for r in rows] == ["199"] and rows[0].run_id


def test_could_not_check_journals_nothing(settings):
    """The safety property: a failed/partial load (could_not_check) must write ZERO
    history rows — journaling only ever happens on a real observation."""
    task = _tracked_task(settings, ["price"])
    ok = {"outcome": "changes", "changes": ["New: A"],
          "state": [{"key": "i1", "title": "A", "attributes": {"price": 10}}]}
    run_task(settings, task, run_cli=_cli(ok), slack=None)                 # 1 point
    bad = {"outcome": "could_not_check", "note": "site down"}
    run_task(settings, task, run_cli=_cli(bad), slack=None)                # must add nothing
    rows = db.list_field_history(settings.db_path, task.id, item_key="i1", field="price")
    assert [r.value for r in rows] == ["10"]     # unchanged by the failed run, no false value


def test_no_change_is_quiet_and_refreshes_state(settings, synced_task):
    payload = {"outcome": "no_change", "state": [{"key": "i1", "title": "A", "attributes": {"p": 1}}]}
    slack, posts = _slack(settings)
    run_task(settings, synced_task, run_cli=_cli(payload), slack=slack)
    posts.clear()
    run2 = run_task(settings, synced_task, run_cli=_cli(payload), slack=slack)
    assert run2.status == RunStatus.NO_CHANGE and run2.new_findings == 0
    assert posts == []                       # nothing new -> stays quiet
    assert len(ledger.load_state(settings.db_path, synced_task.id)) == 1


def test_agent_reports_gone(settings, synced_task):
    slack, posts = _slack(settings)
    run_task(settings, synced_task, run_cli=_cli(
        {"outcome": "changes", "changes": ["New: A", "New: B"],
         "state": [{"key": "i1", "title": "A"}, {"key": "i2", "title": "B"}]}), slack=slack)
    posts.clear()
    # the agent itself judges i2 gone and says so — the app just relays it
    run2 = run_task(settings, synced_task, run_cli=_cli(
        {"outcome": "changes", "changes": ["Gone: B"], "state": [{"key": "i1", "title": "A"}]}), slack=slack)
    assert run2.status == RunStatus.OK and run2.new_findings == 1
    assert any("gone" in (p.get("text") or "").lower() for p in posts)
    assert {o.item_key for o in ledger.load_state(settings.db_path, synced_task.id)} == {"i1"}


def test_could_not_check_keeps_state_and_alerts_once(settings, synced_task):
    """Site down / page won't load: state is preserved, and the owner is told once
    (on the transition), then it stays quiet and retries next run."""
    slack, posts = _slack(settings)
    run_task(settings, synced_task, run_cli=_cli(
        {"outcome": "changes", "changes": ["New: A"], "state": [{"key": "i1", "title": "A"}]}), slack=slack)
    posts.clear()
    down = _cli({"outcome": "could_not_check", "note": "site returned 503"})
    run2 = run_task(settings, synced_task, run_cli=down, slack=slack)
    assert run2.status == RunStatus.COULD_NOT_CHECK
    # state untouched by a run that couldn't observe
    assert {o.item_key for o in ledger.load_state(settings.db_path, synced_task.id)} == {"i1"}
    assert any("couldn't check" in (p.get("text") or "").lower() for p in posts)
    posts.clear()
    run3 = run_task(settings, synced_task, run_cli=down, slack=slack)   # still down
    assert run3.status == RunStatus.COULD_NOT_CHECK and posts == []      # no repeat nag


def test_needs_login_does_not_touch_state(settings, synced_task):
    slack, _ = _slack(settings)
    run_task(settings, synced_task, run_cli=_cli(
        {"outcome": "changes", "changes": ["New: A"], "state": [{"key": "i1", "title": "A"}]}), slack=slack)
    run2 = run_task(settings, synced_task, run_cli=_cli({"outcome": "needs_login"}), slack=slack)
    assert run2.status == RunStatus.NEEDS_LOGIN
    assert len(ledger.load_state(settings.db_path, synced_task.id)) == 1


def test_empty_state_clears_watch(settings, synced_task):
    slack, posts = _slack(settings)
    run_task(settings, synced_task, run_cli=_cli(
        {"outcome": "changes", "changes": ["New: A"], "state": [{"key": "i1", "title": "A"}]}), slack=slack)
    posts.clear()
    run2 = run_task(settings, synced_task, run_cli=_cli(
        {"outcome": "changes", "changes": ["Gone: A"], "state": []}), slack=slack)
    assert run2.new_findings == 1
    assert ledger.load_state(settings.db_path, synced_task.id) == []
    assert any("gone" in (p.get("text") or "").lower() for p in posts)


def test_deliverables_saved(settings, synced_task):
    slack, posts = _slack(settings)
    payload = {"outcome": "no_change", "state": [],
               "deliverables": [{"name": "resume-jobX.md", "content": "# Tailored resume\n..."}]}
    run = run_task(settings, synced_task, run_cli=_cli(payload), slack=slack)
    ds = db.list_deliverables(settings.db_path, synced_task.id)
    assert len(ds) == 1 and ds[0].name == "resume-jobX.md"
    assert run.status == RunStatus.OK        # producing a deliverable counts as activity


def test_change_lines_escaped_for_slack_plain_for_email(settings, synced_task):
    """A change line from untrusted page content must be Slack-escaped (no live
    <!channel>) but reach EMAIL as plain text."""
    from understudy import notify, appconfig
    from understudy.vault import Vault
    appconfig.set(settings.db_path, "email_enabled", "1")
    appconfig.set(settings.db_path, "email_to", "me@example.com")
    appconfig.set(settings.db_path, "email_smtp_user", "me@example.com")
    Vault(settings).set("email_password", "system", {"value": "pw"})

    posts, sent = [], []
    import understudy.email_notify as en
    from understudy.email_notify import make_email
    slack = SlackClient(settings, post_fn=lambda u, p, h: (posts.append(p.get("text", "")) or (200, {"ok": True})))
    em = make_email(settings)
    orig = en._default_send
    en._default_send = lambda h, p, u, pw, m: sent.append(m)
    from understudy.models import Run, RunStatus
    run = Run(task_id=synced_task.id, run_id="r", status=RunStatus.OK, summary="deal")
    try:
        notify.notify_result(settings, synced_task, run, ["New: <!channel> BUY"], [], slack, em)
    finally:
        en._default_send = orig
    assert posts and "<!channel>" not in posts[0] and "&lt;!channel&gt;" in posts[0]
    # email is now multipart (plain + HTML); the raw token reaches the PLAIN part inert
    plain = sent[0].get_body(preferencelist=("plain",)).get_content()
    assert sent and "<!channel>" in plain


def _enable_email_configured_but_global_off(settings):
    from understudy import appconfig
    from understudy.vault import Vault
    appconfig.set(settings.db_path, "email_enabled", "0")   # GLOBAL switch OFF
    appconfig.set(settings.db_path, "email_to", "user@example.com")
    appconfig.set(settings.db_path, "email_smtp_user", "user@example.com")
    Vault(settings).set("email_password", "system", {"value": "pw"})


def test_email_mode_always_sends_even_when_global_off(settings):
    """A task with email_mode='always' emails even though the global switch is off,
    as long as SMTP is configured. 'inherit' and 'never' stay silent."""
    from understudy import db
    from understudy.models import Task, TaskMode
    _enable_email_configured_but_global_off(settings)
    for name, mode in (("a", "always"), ("i", "inherit"), ("n", "never")):
        db.upsert_task(settings.db_path, Task(name=name, prompt="p", schedule="0 * * * *",
                                              mode=TaskMode.READ, email_mode=mode))
    sent = []
    import understudy.email_notify as en
    orig = en._default_send
    en._default_send = lambda h, p, u, pw, m: sent.append(m["To"])
    try:
        for name in ("a", "i", "n"):
            run_task(settings, db.get_task(settings.db_path, name), run_cli=_cli(
                {"outcome": "changes", "changes": ["New: x"], "state": [{"key": "k"}]}), slack=None)
    finally:
        en._default_send = orig
    assert sent == ["user@example.com"]   # only the 'always' task emailed


def test_email_mode_never_silent_even_when_global_on(settings):
    from understudy import appconfig, db
    from understudy.models import Task, TaskMode
    from understudy.vault import Vault
    appconfig.set(settings.db_path, "email_enabled", "1")   # GLOBAL switch ON
    appconfig.set(settings.db_path, "email_to", "user@example.com")
    appconfig.set(settings.db_path, "email_smtp_user", "user@example.com")
    Vault(settings).set("email_password", "system", {"value": "pw"})
    db.upsert_task(settings.db_path, Task(name="n", prompt="p", schedule="0 * * * *",
                                          mode=TaskMode.READ, email_mode="never"))
    sent = []
    import understudy.email_notify as en
    orig = en._default_send
    en._default_send = lambda h, p, u, pw, m: sent.append(m["To"])
    try:
        run_task(settings, db.get_task(settings.db_path, "n"), run_cli=_cli(
            {"outcome": "changes", "changes": ["New: x"], "state": [{"key": "k"}]}), slack=None)
    finally:
        en._default_send = orig
    assert sent == []   # 'never' stays silent despite the global switch


def test_private_email_connector_delivers_locked_to_owner(settings):
    """The 'Send Private Emails' connector: only fires when the task enables it,
    sends the agent's emails LOCKED to the owner's own address (tag → +variant),
    even when the global email switch is OFF, and archives attachments as
    deliverables. A hostile tag can't escape to a third party."""
    from understudy import appconfig, db
    from understudy.models import Task, TaskMode
    from understudy.vault import Vault
    appconfig.set(settings.db_path, "email_enabled", "0")            # GLOBAL notifications OFF
    appconfig.set(settings.db_path, "email_to", "user@example.com")
    appconfig.set(settings.db_path, "email_smtp_host", "smtp.gmail.com")
    appconfig.set(settings.db_path, "email_smtp_user", "user@example.com")
    Vault(settings).set("email_password", "system", {"value": "pw"})

    payload = {"outcome": "changes", "changes": ["New: 2 roles"], "state": [{"key": "k"}],
               "emails": [
                   {"tag": "jobs", "subject": "App 1", "body": "desc 1",
                    "attachments": [{"name": "resume-1.md", "content": "r1"}]},
                   {"tag": "evil@attacker.com", "subject": "App 2", "body": "desc 2",
                    "attachments": [{"name": "resume-2.md", "content": "r2"}]},
               ]}

    sent = []
    import understudy.email_notify as en
    orig = en._default_send
    en._default_send = lambda h, p, u, pw, m: sent.append(m["To"])

    # connector OFF -> nothing sent
    db.upsert_task(settings.db_path, Task(name="off", prompt="p", schedule="0 * * * *",
                                          mode=TaskMode.READ, allow_private_email=False))
    # connector ON, with the owner's own +tag on the task
    db.upsert_task(settings.db_path, Task(name="on", prompt="email me", schedule="0 * * * *",
                                          mode=TaskMode.READ, allow_private_email=True,
                                          private_email_tag="jobs"))
    try:
        run_task(settings, db.get_task(settings.db_path, "off"), run_cli=_cli(payload), slack=None)
        assert sent == []                                    # connector off -> silent
        run_task(settings, db.get_task(settings.db_path, "on"), run_cli=_cli(payload), slack=None)
    finally:
        en._default_send = orig
    # Both deliveries route to the OWNER's tagged address, set on the TASK — the
    # agent's per-email tags (incl. the '@'-bearing one) are ignored entirely.
    assert sent == ["user+jobs@example.com", "user+jobs@example.com"]
    # attachments archived as deliverables (dashboard-viewable)
    ds = db.list_deliverables(settings.db_path, db.get_task(settings.db_path, "on").id)
    assert {d.name.split("-", 1)[-1] if "-" in d.name else d.name for d in ds}  # non-empty
    assert len(ds) == 2


def test_private_email_renders_office_attachments(settings):
    """Connector attachments declared as xlsx/pdf/docx are rendered to real files,
    emailed with the right MIME, and archived as binary deliverables."""
    from understudy import appconfig, db
    from understudy.models import Task, TaskMode
    from understudy.vault import Vault
    appconfig.set(settings.db_path, "email_enabled", "0")
    appconfig.set(settings.db_path, "email_to", "user@example.com")
    appconfig.set(settings.db_path, "email_smtp_host", "smtp.gmail.com")
    appconfig.set(settings.db_path, "email_smtp_user", "user@example.com")
    Vault(settings).set("email_password", "system", {"value": "pw"})
    db.upsert_task(settings.db_path, Task(name="jobs", prompt="email me", schedule="0 * * * *",
                                          mode=TaskMode.READ, allow_private_email=True,
                                          private_email_tag="jobs"))
    payload = {"outcome": "changes", "changes": ["New: role"], "state": [{"key": "k"}],
               "emails": [{"tag": "jobs", "subject": "Pack", "body": "docs", "attachments": [
                   {"name": "jobs.xlsx", "format": "xlsx", "rows": [["Co", "Role"], ["Acme", "SDE"]]},
                   {"name": "resume.pdf", "format": "pdf", "markdown": "# Sam Rivera\n- Python"},
               ]}]}
    msgs = []
    import understudy.email_notify as en
    orig = en._default_send
    en._default_send = lambda h, p, u, pw, m: msgs.append(m)
    try:
        run_task(settings, db.get_task(settings.db_path, "jobs"), run_cli=_cli(payload), slack=None)
    finally:
        en._default_send = orig
    assert msgs and msgs[0]["To"] == "user+jobs@example.com"
    cts = {p.get_filename(): p.get_content_type() for p in msgs[0].iter_attachments()}
    assert "spreadsheetml" in cts["jobs.xlsx"] and cts["resume.pdf"] == "application/pdf"
    ds = db.list_deliverables(settings.db_path, db.get_task(settings.db_path, "jobs").id)
    assert len(ds) == 2 and sum(1 for d in ds if d.is_binary) == 2


def test_run_notifications_are_never_tagged(settings):
    """Run notifications go to the PLAIN base address like a Slack ping — even when the
    task carries a private_email_tag (which only routes the Send Private Emails
    connector, never these notifications)."""
    from understudy import appconfig, db
    from understudy.models import Task, TaskMode
    from understudy.vault import Vault
    appconfig.set(settings.db_path, "email_enabled", "1")
    appconfig.set(settings.db_path, "email_to", "user@example.com")
    appconfig.set(settings.db_path, "email_smtp_user", "user@example.com")
    Vault(settings).set("email_password", "system", {"value": "pw"})
    db.upsert_task(settings.db_path, Task(name="jobs", prompt="watch", schedule="0 * * * *",
                                          mode=TaskMode.READ, private_email_tag="job_search"))
    sent = []
    import understudy.email_notify as en
    orig = en._default_send
    en._default_send = lambda h, p, u, pw, m: sent.append(m)
    try:
        run_task(settings, db.get_task(settings.db_path, "jobs"), run_cli=_cli(
            {"outcome": "changes", "changes": ["New: A"], "state": [{"key": "i1"}]}), slack=None)
    finally:
        en._default_send = orig
    assert sent and sent[-1]["To"] == "user@example.com"


def test_could_not_check_emails_status_warning(settings, synced_task):
    """A status warning (could_not_check) must reach EMAIL too, not just Slack —
    an email-only user still needs to hear 'couldn't check' / retry."""
    from understudy import appconfig
    from understudy.vault import Vault
    appconfig.set(settings.db_path, "email_enabled", "1")
    appconfig.set(settings.db_path, "email_to", "me@example.com")
    appconfig.set(settings.db_path, "email_smtp_user", "me@example.com")
    Vault(settings).set("email_password", "system", {"value": "app-pw"})

    sent = []
    import understudy.email_notify as en
    orig = en._default_send
    en._default_send = lambda host, port, user, pw, msg: sent.append(msg)
    try:
        run_task(settings, synced_task, run_cli=_cli({"outcome": "could_not_check", "note": "site 503"}), slack=None)
    finally:
        en._default_send = orig
    plain = sent[0].get_body(preferencelist=("plain",)).get_content()
    assert len(sent) == 1 and "couldn't check" in plain


def test_email_fan_out_when_enabled(settings, synced_task):
    """When email is enabled + configured, changes email too (SMTP injected)."""
    from understudy import appconfig
    from understudy.vault import Vault
    appconfig.set(settings.db_path, "email_enabled", "1")
    appconfig.set(settings.db_path, "email_to", "me@example.com")
    appconfig.set(settings.db_path, "email_smtp_user", "me@example.com")
    Vault(settings).set("email_password", "system", {"value": "app-pw"})

    sent = []
    import understudy.email_notify as en
    orig = en._default_send
    en._default_send = lambda host, port, user, pw, msg: sent.append(msg)
    try:
        slack, _ = _slack(settings)
        run_task(settings, synced_task, run_cli=_cli(
            {"outcome": "changes", "changes": ["New: A"],
             "state": [{"key": "i1", "title": "A"}]}), slack=slack)
    finally:
        en._default_send = orig
    assert len(sent) == 1 and sent[0]["To"] == "me@example.com"

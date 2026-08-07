"""Round-9 deep tests: Slack Block-Kit size limits, config hostile-env resilience,
global POST rate limiter, duplicate-name upserts, CSRF/session, argv integrity."""
from __future__ import annotations

import dataclasses

import pytest

from understudy import appconfig, db, slack
from understudy.config import Settings
from understudy.models import Asset, McpServer, PromptProposal, Task, TaskMode
from understudy.web import create_app


# ============ Slack Block-Kit hard limits ==============================
def test_proposal_blocks_respect_slack_size_limits():
    """Every section text <= 3000 and every button value <= 2000, even with a
    huge agent-supplied prompt AND reason — else Slack rejects the whole message
    and the user never sees the proposal."""
    class P:
        id = 123456
        proposed_prompt = "P" * 9000
        reason = "R" * 9000
    fallback, blocks = slack.build_proposal_blocks("task-name", P())
    for b in blocks:
        if b.get("type") == "section":
            assert len(b["text"]["text"]) <= 3000, f"section too long: {len(b['text']['text'])}"
        if b.get("type") == "actions":
            for el in b["elements"]:
                assert len(el["value"]) <= 2000


# ============ config resilience to hostile env =========================
def test_config_load_survives_hostile_env(monkeypatch):
    for k, v in {"WEB_PORT": "notaport", "EMAIL_SMTP_PORT": "-1x",
                 "AGENT_TIMEOUT_S": "", "MAX_PROMPT_REWRITES_PER_DAY": "3.5",
                 "POST_MAX_PER_WINDOW": "abc", "CSRF_ENABLED": "maybe"}.items():
        monkeypatch.setenv(k, v)
    s = Settings.load()   # must not raise
    assert s.web_port == 8765 and s.email_smtp_port == 587       # fell back to defaults
    assert s.agent_timeout_s == 900 and s.max_prompt_rewrites_per_day == 3
    assert s.post_max_per_window == 240


# ============ global POST rate limiter -> 429 ==========================
def test_global_post_rate_limit_returns_429(settings):
    s = dataclasses.replace(settings, post_max_per_window=5, post_window_s=60,
                            csrf_enabled=False)
    appconfig.set_password(s.db_path, "pw")
    app = create_app(s); app.config["TESTING"] = True
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["auth"] = True
    codes = [c.post("/task/new", data={"name": f"t{i}", "prompt": "p",
                                       "schedule": "0 * * * *"}).status_code
             for i in range(8)]
    assert 429 in codes                     # the cap kicks in
    assert codes.count(429) >= 1


# ============ duplicate-name upserts never 500 =========================
def test_duplicate_names_upsert_not_500(settings):
    # tasks, secrets, assets, mcp all use ON CONFLICT / upsert — a repeat is an
    # update, never an IntegrityError bubbling to a 500
    from understudy.vault import Vault
    db.upsert_task(settings.db_path, Task(name="dup", prompt="a", schedule="0 * * * *"))
    db.upsert_task(settings.db_path, Task(name="dup", prompt="b", schedule="0 * * * *"))
    assert db.get_task(settings.db_path, "dup").prompt == "b"     # updated, one row
    assert len([t for t in db.list_tasks(settings.db_path) if t.name == "dup"]) == 1
    db.upsert_asset(settings.db_path, Asset(name="a", kind="text", content="1"))
    db.upsert_asset(settings.db_path, Asset(name="a", kind="text", content="2"))
    assert sum(1 for x in db.list_assets(settings.db_path) if x.name == "a") == 1
    db.upsert_mcp_server(settings.db_path, McpServer(name="m", url="u1", auth_kind="none"))
    db.upsert_mcp_server(settings.db_path, McpServer(name="m", url="u2", auth_kind="none"))
    assert db.get_mcp_server(settings.db_path, "m").url == "u2"
    Vault(settings).set("s", "api_key", {"value": "1"})
    Vault(settings).set("s", "api_key", {"value": "2"})
    assert Vault(settings).get("s") == {"value": "2"}


# ============ CSRF token stability + logout ============================
def test_csrf_stable_per_session_and_logout_clears_auth(settings):
    import re
    s = dataclasses.replace(settings, csrf_enabled=True)
    appconfig.set_password(s.db_path, "pw")
    app = create_app(s); app.config["TESTING"] = True
    app.config["SESSION_COOKIE_SECURE"] = False
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["auth"] = True

    def tok():
        m = re.search(r'name="csrf_token" value="([^"]+)"',
                      c.get("/task/new").get_data(as_text=True))
        return m.group(1) if m else None
    t1, t2 = tok(), tok()
    assert t1 and t1 == t2                       # stable across requests in a session
    # a good token passes; logout then clears auth
    r = c.post("/task/new", data={"name": "csok", "prompt": "p",
                                  "schedule": "0 * * * *", "csrf_token": t1})
    assert r.status_code in (302, 200)
    c.post("/logout", data={"csrf_token": t1})
    assert c.get("/").status_code == 302         # bounced to login after logout


# ============ argv integrity with hostile task content =================
def test_build_argv_hostile_prompt_stays_one_arg(settings):
    from understudy import agent
    nasty = "line1\nline2 --dangerous-flag\n--allowedTools=Bash\n; rm -rf /"
    t = Task(name="x", prompt=nasty, schedule="0 * * * *", mode=TaskMode.READ, id=1)
    argv = agent.build_argv(settings, t)
    # the whole prompt is exactly ONE argv element (right after -p) — never split
    # into flags; and the allowlist CSV is a single element with no injected tool
    pi = argv.index("-p")
    assert argv[pi + 1] == agent.build_prompt(settings, t)   # intact, single arg
    ai = argv.index("--allowedTools")
    assert "Bash" not in argv[ai + 1]                        # prompt can't inject a tool


# ============ MCP control server survives non-object JSON-RPC ==========
def test_mcp_handle_message_non_dict_does_not_crash(settings):
    from understudy import mcp_server
    # a JSON-RPC batch array, a bare scalar, a string — all valid JSON, not objects
    for bad in ([], [{"jsonrpc": "2.0"}], 5, "hi", None, 3.14):
        assert mcp_server.handle_message(settings, bad) is None   # dropped, never raises


def test_mcp_serve_stdio_survives_batch_line(settings):
    import io
    from understudy import mcp_server
    # a batch line then a valid initialize — the server must not die on the batch
    stdin = io.StringIO('[]\n{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n')
    stdout = io.StringIO()
    mcp_server.serve_stdio(settings, stdin=stdin, stdout=stdout)   # returns cleanly at EOF
    assert '"id": 1' in stdout.getvalue() or '"id":1' in stdout.getvalue()  # initialize answered


# ============ change notification respects Slack size limit ==========
def test_change_message_respects_slack_size_limit():
    from understudy import notify
    # an agent-controlled change line of pathological length must be bounded so a
    # section can't exceed Slack's 3000-char cap and drop the whole message.
    subject, body = notify.format_changes("task", "s", ["New: " + "T" * 9000, "Changed: ok"])
    for line in body.split("\n"):
        assert len(line) <= 3000


# ============ duration env vars are clamped to a floor =================
def test_env_int_clamps_negative_durations(monkeypatch):
    monkeypatch.setenv("AGENT_TIMEOUT_S", "-5")
    monkeypatch.setenv("SCHEDULER_RELOAD_S", "0")
    monkeypatch.setenv("POST_MAX_PER_WINDOW", "0")   # 0 must STAY valid (disables limiter)
    s = Settings.load()
    assert s.agent_timeout_s >= 1                      # negative clamped up
    assert s.scheduler_reload_s >= 1
    assert s.post_max_per_window == 0                  # count field: 0 preserved


def test_change_message_caps_line_count():
    """A run with hundreds of change lines must be capped + summarized, not dumped
    whole (which would blow Slack's message limits)."""
    from understudy import notify
    _, body = notify.format_changes("task", "s", [f"New: item {i}" for i in range(200)])
    lines = body.split("\n")
    assert len(lines) <= 45                                  # head + cap + overflow note
    assert any("more" in ln for ln in lines)                 # overflow summarized


def test_mcp_tools_call_non_dict_params_does_not_crash(settings):
    """tools/call with `params` as an array/scalar (legal JSON-RPC by-position)
    must not crash — the process-kill path the final review found."""
    from understudy import mcp_server
    for bad_params in ([], "x", 123, None):
        msg = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": bad_params}
        resp = mcp_server.handle_message(settings, msg)   # must not raise
        assert resp["id"] == 7                              # id echoed
        assert "result" in resp or "error" in resp


def test_mcp_serve_stdio_backstop_survives_any_handler_error(settings, monkeypatch):
    """Even if a handler raises unexpectedly, serve_stdio drops that line and keeps
    serving — one bad request can never kill the user's MCP session."""
    import io
    from understudy import mcp_server
    calls = {"n": 0}
    real = mcp_server.handle_message

    def flaky(s, m):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")     # first message explodes
        return real(s, m)

    monkeypatch.setattr(mcp_server, "handle_message", flaky)
    stdin = io.StringIO('{"jsonrpc":"2.0","id":1,"method":"anything"}\n'
                        '{"jsonrpc":"2.0","id":2,"method":"initialize","params":{}}\n')
    stdout = io.StringIO()
    mcp_server.serve_stdio(settings, stdin=stdin, stdout=stdout)   # does not raise
    assert '"id": 2' in stdout.getvalue() or '"id":2' in stdout.getvalue()  # survived + served #2


def test_slack_headers_bounded_for_pathological_task_name():
    from understudy.models import Run, RunStatus
    huge = "N" * 5000
    class P:
        id = 1; proposed_prompt = "p"; reason = "r"
    _, pblocks = slack.build_proposal_blocks(huge, P())
    for b in pblocks:
        if b.get("type") == "section":
            assert len(b["text"]["text"]) <= 3000

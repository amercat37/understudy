import json
from pathlib import Path

from understudy import agent
from understudy.agent import agent_env, build_argv, parse_result, run_agent


def _wrapped(result_text: str, cost=0.01) -> str:
    return json.dumps({"result": result_text, "total_cost_usd": cost})


def test_parse_changes_and_state():
    inner = ('Here is what I found.\n'
             '{"outcome":"changes","summary":"2 changes",'
             '"changes":["New: Hi","Gone: Old"],'
             '"state":[{"key":"m1","title":"Hi","url":"u","attributes":{"price":5}}]}')
    res = parse_result(0, _wrapped(inner), "")
    assert res.status == "changes"
    assert res.summary == "2 changes"
    assert res.changes == ["New: Hi", "Gone: Old"]
    assert len(res.state) == 1 and res.state[0]["key"] == "m1"
    assert res.cost_usd == 0.01


def test_parse_state_survives_logins():
    """Regression: a run reporting BOTH an observed set AND a login must keep `state`
    as the item list — the logins loop must not clobber it into a bare status string."""
    inner = ('{"outcome":"changes","summary":"s","changes":["New: x"],'
             '"state":[{"key":"1","title":"One","url":"u"}],'
             '"logins":[{"domain":"ebay.com","state":"authenticated"}]}')
    res = parse_result(0, _wrapped(inner), "")
    assert isinstance(res.state, list) and res.state[0]["key"] == "1"
    assert res.logins == [{"domain": "ebay.com", "state": "authenticated"}]


def test_parse_pending_actions():
    """The confirm-flow contract: pending_actions parse into typed, bounded dicts;
    a malformed entry (no description / not a dict) is dropped, not crashed on."""
    inner = ('{"outcome":"no_change","summary":"planned",'
             '"pending_actions":['
             '{"capability":"calendar_write","description":"Add 3 events","detail":"...","irreversible":false},'
             '{"capability":"web_write","description":"Buy item"},'   # irreversible defaults True
             '{"description":""},'                                     # dropped (no description)
             '"junk"]}')                                              # dropped (not a dict)
    res = parse_result(0, _wrapped(inner), "")
    assert len(res.pending_actions) == 2
    assert res.pending_actions[0]["capability"] == "calendar_write"
    assert res.pending_actions[0]["irreversible"] is False
    assert res.pending_actions[1]["irreversible"] is True  # default when omitted


def test_parse_pending_action_params():
    """App-mediated actions (email_send) carry structured params the app performs on approval."""
    inner = ('{"outcome":"no_change","pending_actions":[{"capability":"email_send",'
             '"description":"Email Bob","params":{"to":"bob@x.com","subject":"Hi","body":"yo"}},'
             '{"capability":"calendar_write","description":"no params here"}]}')
    res = parse_result(0, _wrapped(inner), "")
    assert res.pending_actions[0]["params"] == {"to": "bob@x.com", "subject": "Hi", "body": "yo"}
    assert res.pending_actions[1]["params"] == {}  # absent -> empty dict, never None


def test_parse_pending_action_params_from_detail_object():
    """Robustness: some models put the structured object in `detail` instead of `params` —
    accept it either way so an email_send action isn't left with empty params."""
    inner = ('{"outcome":"no_change","pending_actions":[{"capability":"email_send",'
             '"description":"Email Bob","detail":{"to":"bob@acme.com","subject":"Hi","body":"yo"}}]}')
    res = parse_result(0, _wrapped(inner), "")
    assert res.pending_actions[0]["params"] == {"to": "bob@acme.com", "subject": "Hi", "body": "yo"}
    assert res.pending_actions[0]["detail"] == ""  # object was lifted into params, not stringified


def test_parse_pending_action_params_from_detail_json_string():
    """The model may also put the object in `detail` as a JSON STRING — still lift it."""
    inner = ('{"outcome":"no_change","pending_actions":[{"capability":"email_send",'
             '"description":"Email Bob",'
             '"detail":"{\\"to\\": \\"bob@acme.com\\", \\"subject\\": \\"Hi\\", \\"body\\": \\"yo\\"}"}]}')
    res = parse_result(0, _wrapped(inner), "")
    assert res.pending_actions[0]["params"] == {"to": "bob@acme.com", "subject": "Hi", "body": "yo"}


def test_parse_pending_action_plain_detail_stays_detail():
    """A plain-text detail (not an object) stays in detail, params empty."""
    inner = ('{"outcome":"no_change","pending_actions":[{"capability":"calendar_write",'
             '"description":"Add event","detail":"Sept 12 3pm, title Foo"}]}')
    res = parse_result(0, _wrapped(inner), "")
    assert res.pending_actions[0]["detail"] == "Sept 12 3pm, title Foo"
    assert res.pending_actions[0]["params"] == {}


def test_parse_needs_login():
    inner = '{"outcome":"needs_login","summary":"logged out"}'
    res = parse_result(0, _wrapped(inner), "")
    assert res.status == "needs_login"


def test_parse_could_not_check_carries_note():
    inner = '{"outcome":"could_not_check","note":"site returned 503"}'
    res = parse_result(0, _wrapped(inner), "")
    assert res.status == "could_not_check" and res.note == "site returned 503"
    assert res.state is None


def test_parse_extracts_prompt_proposal():
    inner = ('{"outcome":"no_change","summary":"s","state":[],'
             '"prompt_proposal":{"prompt":"a better prompt","reason":"page changed"}}')
    res = parse_result(0, _wrapped(inner), "")
    assert res.proposal_prompt == "a better prompt"
    assert res.proposal_reason == "page changed"


def test_parse_without_proposal_leaves_fields_empty():
    inner = '{"outcome":"no_change","summary":"s","state":[]}'
    res = parse_result(0, _wrapped(inner), "")
    assert res.proposal_prompt == "" and res.proposal_reason == ""


def test_parse_json_with_brace_inside_string_value():
    # a '}' inside a string value must not confuse the extractor
    inner = 'Here is my result. {"outcome":"no_change","summary":"contains a } brace","state":[]}'
    res = parse_result(0, _wrapped(inner), "")
    assert res.status == "no_change" and res.summary == "contains a } brace"


def test_parse_picks_outer_object_not_nested():
    inner = 'prose {"outcome":"changes","summary":"s","state":[{"key":"k","attributes":{"a":1}}]}'
    res = parse_result(0, _wrapped(inner), "")
    assert res.status == "changes" and len(res.state) == 1 and res.state[0]["key"] == "k"


def test_state_absent_is_none_present_empty_is_list():
    # no 'state' key -> None (nothing observed, e.g. could_not_check)
    r1 = parse_result(0, _wrapped('{"outcome":"could_not_check"}'), "")
    assert r1.state is None
    # 'state' present but empty -> [] (a watch that currently sees nothing)
    r2 = parse_result(0, _wrapped('{"outcome":"changes","state":[]}'), "")
    assert r2.state == []


def test_parse_tolerates_legacy_items_and_status_keys():
    # old field names still parse (status->status, items->state)
    res = parse_result(0, _wrapped('{"status":"ok","items":[{"key":"k"}]}'), "")
    assert res.status == "ok" and res.state[0]["key"] == "k"


def test_parse_private_emails():
    # An agent-supplied "tag" is ignored on parse — the app owns the recipient, so a
    # tag the model emits must never survive into the prepared email.
    inner = ('{"outcome":"changes","state":[],"emails":[{"subject":"Job 1","body":"desc",'
             '"tag":"jobs","attachments":[{"name":"resume.md","content":"..."}]}]}')
    res = parse_result(0, _wrapped(inner), "")
    assert len(res.emails) == 1
    e = res.emails[0]
    assert e["subject"] == "Job 1" and "tag" not in e
    assert e["attachments"] == [{"name": "resume.md", "content": "..."}]


def test_parse_logins():
    inner = ('{"outcome":"changes","state":[],'
             '"logins":[{"domain":"ebay.com","state":"authenticated"},'
             '{"domain":"amazon.com","state":"needs_login"}]}')
    res = parse_result(0, _wrapped(inner), "")
    assert res.logins == [{"domain": "ebay.com", "state": "authenticated"},
                          {"domain": "amazon.com", "state": "needs_login"}]


def test_parse_logins_tolerates_malformed():
    # non-list, non-dict entries, missing/unknown state, blank domain -> dropped, no crash
    for bad in ('"a string"', "7", "null"):
        assert parse_result(0, _wrapped('{"outcome":"changes","logins":' + bad + ',"state":[]}'), "").logins == []
    inner = ('{"outcome":"changes","state":[],"logins":['
             '{"domain":"ok.com","state":"authenticated"},'   # kept
             '{"domain":"","state":"needs_login"},'           # blank domain -> dropped
             '{"domain":"x.com","state":"maybe"},'            # unknown state -> dropped
             '"notadict"]}')                                  # non-dict -> dropped
    res = parse_result(0, _wrapped(inner), "")
    assert res.logins == [{"domain": "ok.com", "state": "authenticated"}]


def test_parse_emails_tolerates_malformed():
    # non-list / non-dict entries / bad attachments type must not crash — safe list out
    for bad in ('"a string"', "5", '{"x":1}'):
        assert parse_result(0, _wrapped('{"outcome":"changes","emails":' + bad + ',"state":[]}'), "").emails == []
    r = parse_result(0, _wrapped('{"outcome":"changes","emails":[{"subject":"ok","attachments":"nope"}],"state":[]}'), "")
    assert r.emails and r.emails[0]["attachments"] == []


def test_parse_tolerates_malformed_changes_type():
    """A real model sometimes emits `changes` as a bare string or a number instead
    of a list — that must not crash the run or become garbage char-by-char lines."""
    # string -> dropped (not iterated char-by-char)
    assert parse_result(0, _wrapped('{"outcome":"changes","changes":"New: x","state":[]}'), "").changes == []
    # number -> dropped (was: TypeError, crashed the run)
    assert parse_result(0, _wrapped('{"outcome":"changes","changes":5,"state":[]}'), "").changes == []
    # dict -> dropped
    assert parse_result(0, _wrapped('{"outcome":"changes","changes":{"a":1},"state":[]}'), "").changes == []
    # a genuine list still works, with blanks filtered
    assert parse_result(0, _wrapped('{"outcome":"changes","changes":["New: x","  "],"state":[]}'), "").changes == ["New: x"]


def test_parse_missing_json_is_error_but_keeps_transcript():
    res = parse_result(0, _wrapped("I looked but forgot to emit JSON."), "")
    assert res.status == "error"
    assert "did not return" in res.error
    assert "forgot to emit" in res.raw


def test_parse_nonzero_exit_with_no_output_is_error():
    res = parse_result(1, "", "boom")
    assert res.status == "error"
    assert "boom" in res.error


def test_build_argv_includes_readonly_tools_and_json(settings, sample_task):
    argv = build_argv(settings, sample_task)
    assert argv[0] == settings.claude_bin
    assert "-p" in argv
    assert "--output-format" in argv and "json" in argv
    tools_idx = argv.index("--allowedTools") + 1
    assert "WebFetch" in argv[tools_idx]
    assert "mcp__playwright__browser_navigate" in argv[tools_idx]


def test_build_argv_disallows_write_tools_for_read_task(settings, sample_task):
    """A read task must NOT be able to write files. --permission-mode acceptEdits would
    otherwise auto-approve Write/Edit even though they're not in --allowedTools (a read
    run really did create /app/testout.txt). --disallowedTools is the explicit guard."""
    argv = build_argv(settings, sample_task, execute=False)
    assert "--disallowedTools" in argv
    disallowed = argv[argv.index("--disallowedTools") + 1]
    for t in ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash"):
        assert t in disallowed
    # and they are genuinely NOT in the allowlist
    allowed = argv[argv.index("--allowedTools") + 1]
    assert "Write" not in allowed and "Bash" not in allowed


def test_build_argv_mcp_config_is_absolute(settings, sample_task, tmp_path, monkeypatch):
    """The agent runs in its own scratch cwd (privilege drop), so a relative --mcp-config
    (the default '.mcp.json') would resolve against that cwd and be missing → claude exits
    1 before any work. build_argv must emit an ABSOLUTE config path. Regression."""
    monkeypatch.chdir(tmp_path)
    Path(".mcp.json").write_text("{}")
    argv = build_argv(settings, sample_task, mcp_config_path=Path(".mcp.json"))
    i = argv.index("--mcp-config") + 1
    assert Path(argv[i]).is_absolute()
    assert argv[i] == str((tmp_path / ".mcp.json").resolve())


def test_agent_env_sets_token_and_strips_api_key(settings):
    env = agent_env(settings, {"ANTHROPIC_API_KEY": "sk-ant-should-be-removed", "PATH": "/x"})
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == settings.claude_oauth_token
    assert "ANTHROPIC_API_KEY" not in env
    assert env["PATH"] == "/x"


def test_run_agent_with_fake_cli(settings, sample_task):
    def fake_cli(argv, env, timeout):
        inner = '{"outcome":"changes","summary":"1 change","changes":["New: X"],"state":[{"key":"x","title":"X"}]}'
        return 0, _wrapped(inner), ""

    res = run_agent(settings, sample_task, {}, run_cli=fake_cli)
    assert res.status == "changes"
    assert res.changes == ["New: X"] and len(res.state) == 1


def test_per_task_timeout_overrides_global(settings, sample_task):
    """A task's agent_timeout_s wins over the global default."""
    import dataclasses
    seen = {}
    def fake_cli(argv, env, timeout):
        seen["timeout"] = timeout
        return 0, _wrapped('{"outcome":"no_change","summary":"ok"}'), ""

    heavy = dataclasses.replace(sample_task, agent_timeout_s=1800)
    run_agent(settings, heavy, {}, run_cli=fake_cli)
    assert seen["timeout"] == 1800
    assert settings.agent_timeout_s != 1800  # proves it wasn't just the global value


def test_none_timeout_inherits_global(settings, sample_task):
    """agent_timeout_s=None (the common case) uses Settings.agent_timeout_s."""
    seen = {}
    def fake_cli(argv, env, timeout):
        seen["timeout"] = timeout
        return 0, _wrapped('{"outcome":"no_change","summary":"ok"}'), ""

    assert sample_task.agent_timeout_s is None
    run_agent(settings, sample_task, {}, run_cli=fake_cli)
    assert seen["timeout"] == settings.agent_timeout_s


def test_timeout_returns_error_with_partial_breadcrumb(settings, sample_task):
    """On timeout the run errors, and the agent's last output before the kill rides
    the error so a killed run isn't a blank mystery."""
    import subprocess
    def fake_cli(argv, env, timeout):
        raise subprocess.TimeoutExpired(
            argv, timeout, output="…searching LinkedIn: Process Automation Analyst (page 2)")

    res = run_agent(settings, sample_task, {}, run_cli=fake_cli)
    assert res.status == "error"
    assert f"timeout after {settings.agent_timeout_s}s" in res.error
    assert "Process Automation Analyst" in res.error  # the breadcrumb survived


def test_default_run_cli_attaches_partial_output_on_timeout():
    """_default_run_cli group-kills on timeout AND recovers the partial stdout,
    re-raising TimeoutExpired with it attached (edge: real child process)."""
    import subprocess, pytest
    with pytest.raises(subprocess.TimeoutExpired) as ei:
        agent._default_run_cli(["sh", "-c", "echo BREADCRUMB; sleep 30"], {}, timeout=2)
    assert "BREADCRUMB" in (ei.value.output or "")


def test_finish_log_carries_reason_on_could_not_check(settings, sample_task, caplog):
    """A non-clean run must log WHY, so a pasted log is self-diagnosing: the note
    (the reason it couldn't check) rides the 'agent finished' line as detail=."""
    def fake_cli(argv, env, timeout):
        inner = ('{"outcome":"could_not_check","summary":"blocked",'
                 '"note":"hit a bot wall (CAPTCHA) on the listing page"}')
        return 0, _wrapped(inner), ""

    with caplog.at_level("INFO", logger="understudy.agent"):
        res = run_agent(settings, sample_task, {}, run_cli=fake_cli)
    assert res.status == "could_not_check"
    finished = [r.getMessage() for r in caplog.records if "agent finished" in r.getMessage()]
    assert finished and "detail=" in finished[-1]
    assert "bot wall (CAPTCHA)" in finished[-1]


def test_finish_log_omits_detail_on_clean_run(settings, sample_task, caplog):
    """A successful run stays uncluttered — no detail= noise on no_change/changes."""
    def fake_cli(argv, env, timeout):
        inner = '{"outcome":"no_change","summary":"nothing new","state":[{"key":"x","title":"X"}]}'
        return 0, _wrapped(inner), ""

    with caplog.at_level("INFO", logger="understudy.agent"):
        run_agent(settings, sample_task, {}, run_cli=fake_cli)
    finished = [r.getMessage() for r in caplog.records if "agent finished" in r.getMessage()]
    assert finished and "detail=" not in finished[-1]


# --- agent privilege drop (defense-in-depth) ------------------------------------
import dataclasses  # noqa: E402


def test_agent_env_no_privilege_drop_by_default(settings):
    """With agent_uid=0 (default / tests / non-container) the env is unchanged — no HOME
    override — so behaviour is byte-for-byte the historical root run."""
    assert settings.drop_privileges is False
    env = agent_env(settings, {"PATH": "/x"})
    assert "HOME" not in env and "npm_config_cache" not in env


def test_agent_env_privilege_drop_points_home_at_agent(settings):
    """When dropping to a non-root uid, the child needs a writable HOME (Claude Code +
    npx caches) or it can't run — root's /root is unwritable to it."""
    s = dataclasses.replace(settings, agent_uid=1000, agent_home=Path("/home/pwuser"))
    assert s.drop_privileges is True
    env = agent_env(s, {"PATH": "/x"})
    assert env["HOME"] == "/home/pwuser"
    assert env["npm_config_cache"] == "/home/pwuser/.npm"
    assert env["XDG_CACHE_HOME"] == "/home/pwuser/.cache"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == s.claude_oauth_token  # still authed


def test_privilege_drop_noop_when_unconfigured(settings):
    """agent_uid=0 → no workspace, no Popen extras (the default everywhere but the container)."""
    extra, ws = agent._privilege_drop(settings)
    assert extra == {} and ws is None


def test_privilege_drop_skips_when_not_root(settings, monkeypatch):
    """Configured to drop, but only root can setuid — if we're not root, skip rather than
    crash (covers a dev host running the app unprivileged)."""
    s = dataclasses.replace(settings, agent_uid=1000)
    monkeypatch.setattr(agent.os, "geteuid", lambda: 1234)  # not root
    extra, ws = agent._privilege_drop(s)
    assert extra == {} and ws is None


def test_privilege_drop_builds_workspace_and_kwargs_as_root(settings, tmp_path, monkeypatch):
    """As root with a uid configured: make an agent-owned scratch cwd and the Popen kwargs
    that setuid the child. os.chown is stubbed (the test isn't really root)."""
    s = dataclasses.replace(settings, agent_uid=1000, agent_gid=1000,
                            agent_work_base=tmp_path / "agent-work")
    monkeypatch.setattr(agent.os, "geteuid", lambda: 0)
    chowned = []
    monkeypatch.setattr(agent.os, "chown", lambda p, u, g: chowned.append((str(p), u, g)))
    extra, ws = agent._privilege_drop(s)
    assert ws is not None and ws.exists()
    assert extra["user"] == 1000 and extra["group"] == 1000 and extra["cwd"] == str(ws)
    assert chowned == [(str(ws), 1000, 1000)]  # the workspace was handed to the agent uid


def test_default_run_cli_passes_drop_kwargs_to_popen(monkeypatch):
    """The real CLI runner must forward cwd/user/group (and drop supplementary groups)
    to Popen only when they're provided."""
    seen = {}

    class FakeProc:
        returncode = 0
        def communicate(self, timeout=None):
            return ("out", "err")

    def fake_popen(argv, **kw):
        seen.update(kw)
        return FakeProc()

    monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)
    agent._default_run_cli(["claude"], {}, 10, cwd="/work", user=1000, group=1000)
    assert seen["cwd"] == "/work" and seen["user"] == 1000 and seen["group"] == 1000
    assert seen["extra_groups"] == []
    # and with no drop args, none of those keys are passed
    seen.clear()
    agent._default_run_cli(["claude"], {}, 10)
    assert "user" not in seen and "cwd" not in seen


def test_stage_inputs_and_collect_outputs(settings, tmp_path):
    """Staged inputs land in ./in; files in ./out are collected with binary detection."""
    ws = tmp_path / "run-x"; ws.mkdir()
    agent._stage_inputs(ws, [{"name": "resume.docx", "data": b"\x50\x4b\x03\x04binary"}], settings)
    assert (ws / "in" / "resume.docx").read_bytes().startswith(b"PK")
    assert (ws / "out").is_dir()
    (ws / "out" / "tailored.docx").write_bytes(b"\x50\x4b\x03\x04\x00\xff")   # binary
    (ws / "out" / "notes.txt").write_text("hello")                           # text
    got = {f["name"]: f["is_binary"] for f in agent._collect_outputs(ws)}
    assert got == {"tailored.docx": True, "notes.txt": False}


def test_stage_inputs_strips_path_traversal(settings, tmp_path):
    ws = tmp_path / "run-y"; ws.mkdir()
    agent._stage_inputs(ws, [{"name": "../../etc/passwd", "data": b"x"}], settings)
    assert (ws / "in" / "passwd").exists()          # basename only, no escape
    assert not (tmp_path / "etc").exists()


def test_run_agent_collects_produced_files(settings, sample_task, tmp_path, monkeypatch):
    """A documents-style run: the (fake) sandbox writes to ./out and run_agent returns it."""
    s = dataclasses.replace(settings, agent_uid=1000, agent_gid=1000,
                            agent_work_base=tmp_path / "agent-work")
    monkeypatch.setattr(agent.os, "geteuid", lambda: 0)
    monkeypatch.setattr(agent.os, "chown", lambda *a: None)

    def fake_cli(argv, env, timeout, **kw):
        (Path(kw["cwd"]) / "out" / "report.txt").write_text("done")  # emulate the sandbox
        return 0, _wrapped('{"outcome":"no_change","summary":"made a report"}'), ""

    res = run_agent(s, sample_task, {}, run_cli=fake_cli, collect_outputs=True)
    assert res.status == "no_change"
    assert [f["name"] for f in res.produced_files] == ["report.txt"]
    assert res.produced_files[0]["data"] == b"done"


def test_run_agent_forwards_drop_kwargs_end_to_end(settings, sample_task, tmp_path, monkeypatch):
    """Integration of the plumbing: a root run with agent_uid set forwards cwd/user/group
    into run_cli AND cleans up the workspace afterward."""
    s = dataclasses.replace(settings, agent_uid=1000, agent_gid=1000,
                            agent_work_base=tmp_path / "agent-work")
    monkeypatch.setattr(agent.os, "geteuid", lambda: 0)
    monkeypatch.setattr(agent.os, "chown", lambda p, u, g: None)
    captured = {}

    def fake_cli(argv, env, timeout, **kw):
        captured.update(kw)
        captured["ws_existed"] = Path(kw["cwd"]).exists()
        return 0, _wrapped('{"outcome":"no_change","summary":"ok"}'), ""

    res = run_agent(s, sample_task, {}, run_cli=fake_cli)
    assert res.status == "no_change"
    assert captured["user"] == 1000 and captured["group"] == 1000
    assert captured["ws_existed"] is True
    assert not Path(captured["cwd"]).exists()  # cleaned up after the run


def test_run_agent_missing_binary(settings, sample_task):
    def boom(argv, env, timeout):
        raise FileNotFoundError()

    res = run_agent(settings, sample_task, {}, run_cli=boom)
    assert res.status == "error"
    assert "not found" in res.error


def test_default_run_cli_group_kills_whole_tree_on_timeout(tmp_path):
    """On timeout the agent's entire process group is killed — a grandchild
    (stand-in for the orphaned Chromium tree) must not survive as an orphan."""
    import os
    import subprocess
    import time
    import pytest
    pidfile = tmp_path / "grandchild.pid"
    # parent shell backgrounds a long grandchild, records its pid, then waits
    argv = ["sh", "-c", f"(sleep 30 & echo $! > {pidfile}; wait)"]
    with pytest.raises(subprocess.TimeoutExpired):
        agent._default_run_cli(argv, dict(os.environ), timeout=1)
    time.sleep(0.4)
    gc = int(pidfile.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(gc, 0)               # grandchild is dead, not orphaned to PID 1


# --- token usage (telemetry only) ------------------------------------------------
import pytest  # noqa: E402
from understudy.agent import parse_result, parse_usage  # noqa: E402

_MODEL_USAGE = {
    "helper-model": {"inputTokens": 900, "outputTokens": 10, "cacheReadInputTokens": 0,
                     "cacheCreationInputTokens": 0, "costUSD": 0.001},
    "main-model": {"inputTokens": 2, "outputTokens": 400, "cacheReadInputTokens": 24000,
                   "cacheCreationInputTokens": 8000, "costUSD": 0.04},
}


def test_parse_usage_sums_model_usage_and_picks_main_model():
    """modelUsage covers helper-model calls too (the top-level usage block does not),
    so it wins; the main model is the one with the highest cost."""
    tokens, model = parse_usage({"modelUsage": _MODEL_USAGE,
                                 "usage": {"input_tokens": 2, "output_tokens": 400}})
    assert tokens == {"input": 902, "output": 410, "cache_read": 24000, "cache_write": 8000}
    assert model == "main-model"


def test_parse_usage_falls_back_to_usage_block():
    tokens, model = parse_usage({"usage": {"input_tokens": 5, "output_tokens": 7,
                                           "cache_read_input_tokens": 11,
                                           "cache_creation_input_tokens": 13}})
    assert tokens == {"input": 5, "output": 7, "cache_read": 11, "cache_write": 13}
    assert model == ""


@pytest.mark.parametrize("outer", [
    None, "x", {}, {"usage": None}, {"modelUsage": {}}, {"modelUsage": "bad"},
])
def test_parse_usage_absent_or_malformed_is_empty(outer):
    assert parse_usage(outer) == ({}, "")


def test_parse_usage_tolerates_bad_values():
    tokens, _ = parse_usage({"modelUsage": {"m": {"inputTokens": "nope", "outputTokens": None,
                                                  "cacheReadInputTokens": -5, "costUSD": "x"},
                                            "junk": 3}})
    assert tokens == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}


def test_parse_result_carries_tokens():
    inner = '{"outcome":"no_change","summary":"nothing new"}'
    out = json.dumps({"result": inner, "total_cost_usd": 0.05, "modelUsage": _MODEL_USAGE})
    res = parse_result(0, out, "")
    assert res.status == "no_change"
    assert res.tokens["output"] == 410 and res.model == "main-model"


def test_parse_result_without_usage_has_no_tokens():
    """Older CLI / no usage in the wrapper -> tokens empty, run unaffected."""
    res = parse_result(0, _wrapped('{"outcome":"no_change","summary":"x"}'), "")
    assert res.status == "no_change" and res.tokens == {} and res.model == ""


def test_finish_log_includes_tokens_when_reported(settings, sample_task, caplog):
    def fake_cli(argv, env, timeout):
        inner = '{"outcome":"no_change","summary":"nothing new"}'
        return 0, json.dumps({"result": inner, "total_cost_usd": 0.05,
                              "modelUsage": _MODEL_USAGE}), ""

    with caplog.at_level("INFO", logger="understudy.agent"):
        run_agent(settings, sample_task, {}, run_cli=fake_cli)
    finished = [r.getMessage() for r in caplog.records if "agent finished" in r.getMessage()]
    assert "tokens=in:902 out:410 cache_read:24000 cache_write:8000" in finished[-1]

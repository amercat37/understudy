import json

from understudy import db
from understudy.models import RunStatus, SessionState, Task, TaskMode
from understudy.runner import run_task
from understudy.slack import SlackClient


def _wrapped(inner: str) -> str:
    return json.dumps({"result": inner, "total_cost_usd": 0.02})


def _cli_with(inner_json: str):
    def cli(argv, env, timeout):
        return 0, _wrapped(inner_json), ""
    return cli


class CapturingSlack(SlackClient):
    """A SlackClient whose posts we can inspect without a network."""


def _slack(settings):
    posts = []

    def poster(url, payload, headers):
        posts.append(payload)
        return 200, {"ok": True}

    return SlackClient(settings, post_fn=poster), posts


def test_run_task_changes_records_and_posts(settings, synced_task):
    inner = ('{"outcome":"changes","summary":"1 change","changes":["New: Watch $95"],'
             '"state":[{"key":"item-1","title":"Watch","attributes":{"price":95}}],'
             '"logins":[{"domain":"ebay.com","state":"authenticated"}]}')
    slack, posts = _slack(settings)
    run = run_task(settings, synced_task, run_cli=_cli_with(inner), slack=slack)
    assert run.status == RunStatus.OK
    assert run.new_findings == 1
    assert run.cost_usd == 0.02
    assert len(posts) == 1
    # the reported login is marked healthy, keyed on its domain
    sess = db.list_sessions(settings.db_path)
    assert sess[0].site == "ebay.com" and sess[0].state == SessionState.HEALTHY


def test_no_change_is_quiet(settings, synced_task):
    inner = '{"outcome":"no_change","state":[{"key":"item-1","title":"Watch","attributes":{"price":95}}]}'
    slack, posts = _slack(settings)
    run_task(settings, synced_task, run_cli=_cli_with(inner), slack=slack)
    posts.clear()
    run2 = run_task(settings, synced_task, run_cli=_cli_with(inner), slack=slack)
    assert run2.status == RunStatus.NO_CHANGE
    assert run2.new_findings == 0
    assert posts == []  # stayed quiet


def test_agent_reported_change_alerts(settings, synced_task):
    slack, posts = _slack(settings)
    run_task(settings, synced_task,
             run_cli=_cli_with('{"outcome":"changes","changes":["New: W $95"],'
                               '"state":[{"key":"i","title":"W","attributes":{"price":95}}]}'),
             slack=slack)
    posts.clear()
    run2 = run_task(settings, synced_task,
                    run_cli=_cli_with('{"outcome":"changes","changes":["Changed: W $95->$80"],'
                                      '"state":[{"key":"i","title":"W","attributes":{"price":80}}]}'),
                    slack=slack)
    assert run2.status == RunStatus.OK
    assert run2.new_findings == 1
    assert len(posts) == 1


def test_write_task_is_blocked(settings):
    t = Task(name="reply", prompt="reply to all", schedule="0 * * * *",
             mode=TaskMode.WRITE, capabilities=["email_send"])
    db.upsert_task(settings.db_path, t)
    t = db.get_task(settings.db_path, "reply")
    slack, posts = _slack(settings)

    def cli(argv, env, timeout):
        raise AssertionError("agent should never be invoked for a blocked task")

    run = run_task(settings, t, run_cli=cli, slack=slack)
    assert run.status == RunStatus.BLOCKED
    assert "read-only" in run.error
    assert len(posts) == 1  # user is told it was blocked


def test_needs_login_sets_session_and_alerts(settings, synced_task):
    slack, posts = _slack(settings)
    run = run_task(settings, synced_task,
                   run_cli=_cli_with('{"outcome":"needs_login","summary":"logged out",'
                                     '"logins":[{"domain":"ebay.com","state":"needs_login"}]}'),
                   slack=slack)
    assert run.status == RunStatus.NEEDS_LOGIN
    sess = db.list_sessions(settings.db_path)
    assert sess[0].site == "ebay.com" and sess[0].state == SessionState.LOGGED_OUT
    assert "re-login" in posts[0]["text"]


def test_needs_login_without_report_still_alerts_but_no_session_row(settings, synced_task):
    """A login wall with no per-domain report still fires the coarse alert once, but
    writes no session-health row (the agent is the sole source of login state)."""
    slack, posts = _slack(settings)
    run = run_task(settings, synced_task,
                   run_cli=_cli_with('{"outcome":"needs_login","summary":"logged out"}'),
                   slack=slack)
    assert run.status == RunStatus.NEEDS_LOGIN
    assert db.list_sessions(settings.db_path) == []
    assert "re-login" in posts[0]["text"]


def test_agent_error_is_recorded_not_raised(settings, synced_task):
    slack, posts = _slack(settings)
    run = run_task(settings, synced_task, run_cli=_cli_with("no json here"), slack=slack)
    assert run.status == RunStatus.ERROR
    assert run.detail  # transcript kept for debugging


# --- per-domain login health (multi-site tasks) -----------------------------
def _sessions_by_domain(settings):
    return {s.site: s.state for s in db.list_sessions(settings.db_path)}


def test_per_domain_logins_tracked_independently(settings, synced_task):
    """A multi-site run marks each site's login on its own: eBay healthy, Amazon
    logged out — from the SAME run."""
    inner = ('{"outcome":"changes","changes":["New: W $95"],'
             '"state":[{"key":"i","title":"W"}],'
             '"logins":[{"domain":"ebay.com","state":"authenticated"},'
             '{"domain":"amazon.com","state":"needs_login"}]}')
    run = run_task(settings, synced_task, run_cli=_cli_with(inner), slack=None)
    assert run.status == RunStatus.OK
    states = _sessions_by_domain(settings)
    assert states["ebay.com"] == SessionState.HEALTHY
    assert states["amazon.com"] == SessionState.LOGGED_OUT


def test_needs_login_names_the_specific_site(settings, synced_task):
    """On a needs_login outcome the alert names the domain that lapsed, not the task's
    single site label; the healthy site is untouched-by-alert."""
    slack, posts = _slack(settings)
    inner = ('{"outcome":"needs_login","summary":"amazon wall",'
             '"logins":[{"domain":"ebay.com","state":"authenticated"},'
             '{"domain":"amazon.com","state":"needs_login"}]}')
    run = run_task(settings, synced_task, run_cli=_cli_with(inner), slack=slack)
    assert run.status == RunStatus.NEEDS_LOGIN
    states = _sessions_by_domain(settings)
    assert states["ebay.com"] == SessionState.HEALTHY
    assert states["amazon.com"] == SessionState.LOGGED_OUT
    assert "amazon.com" in posts[0]["text"] and "re-login" in posts[0]["text"]


def test_relogin_alert_only_on_new_transition(settings, synced_task):
    """Two consecutive runs with the same site logged out alert once (the transition),
    not every run."""
    slack, posts = _slack(settings)
    inner = ('{"outcome":"needs_login","summary":"wall",'
             '"logins":[{"domain":"amazon.com","state":"needs_login"}]}')
    run_task(settings, synced_task, run_cli=_cli_with(inner), slack=slack)
    assert len(posts) == 1
    posts.clear()
    run_task(settings, synced_task, run_cli=_cli_with(inner), slack=slack)
    assert posts == []  # already logged out — no repeat nag


def test_no_login_report_creates_no_session_rows(settings, synced_task):
    """A run that reports no `logins` (e.g. a task that never logs in) writes no
    session-health rows — login state comes only from the agent's report."""
    inner = '{"outcome":"no_change","state":[{"key":"i","title":"W"}]}'
    run_task(settings, synced_task, run_cli=_cli_with(inner), slack=None)
    assert db.list_sessions(settings.db_path) == []


def test_prune_deliverables_helper_trims_db_and_disk(settings, synced_task):
    """runner._prune_deliverables keeps the newest N per task and deletes the matching
    on-disk inspection copies (named '<run_id>-<file>')."""
    import dataclasses
    from understudy import runner
    from understudy.models import Deliverable
    s = dataclasses.replace(settings, deliverable_retention_per_task=2)
    out = s.tasks_dir / str(synced_task.id) / "out"
    out.mkdir(parents=True)
    for i in range(5):
        db.create_deliverable(s.db_path, Deliverable(
            task_id=synced_task.id, run_id=f"run{i:02d}", name=f"f{i}.txt", content="x"))
        (out / f"run{i:02d}-f{i}.txt").write_text("x")
    runner._prune_deliverables(s, synced_task)
    assert len(db.list_deliverables(s.db_path, synced_task.id, limit=100)) == 2
    assert sorted(p.name for p in out.iterdir()) == ["run03-f3.txt", "run04-f4.txt"]


def test_prune_deliverables_helper_zero_is_noop(settings, synced_task):
    import dataclasses
    from understudy import runner
    from understudy.models import Deliverable
    s = dataclasses.replace(settings, deliverable_retention_per_task=0)
    for i in range(4):
        db.create_deliverable(s.db_path, Deliverable(
            task_id=synced_task.id, run_id=f"r{i}", name=f"f{i}.txt", content="x"))
    runner._prune_deliverables(s, synced_task)
    assert len(db.list_deliverables(s.db_path, synced_task.id, limit=100)) == 4


# --- on-demand "Verify login" (taskless read-only login check) ---------------
def test_verify_login_authenticated_updates_health(settings):
    from understudy import runner
    inner = ('{"outcome":"no_change","summary":"signed in as Sam Rivera",'
             '"logins":[{"domain":"ebay.com","state":"authenticated"}]}')
    res = runner.verify_login(settings, "ebay.com", run_cli=_cli_with(inner))
    assert res["state"] == "authenticated"
    states = {s.site: s.state for s in db.list_sessions(settings.db_path)}
    assert states["ebay.com"] == SessionState.HEALTHY


def test_verify_login_needs_login_updates_health(settings):
    from understudy import runner
    inner = ('{"outcome":"no_change","summary":"hit a login wall",'
             '"logins":[{"domain":"ebay.com","state":"needs_login"}]}')
    res = runner.verify_login(settings, "https://www.ebay.com/", run_cli=_cli_with(inner))
    assert res["state"] == "needs_login"           # domain normalized to ebay.com
    states = {s.site: s.state for s in db.list_sessions(settings.db_path)}
    assert states["ebay.com"] == SessionState.LOGGED_OUT


def test_verify_login_could_not_check_leaves_health_untouched(settings):
    from understudy import runner
    inner = '{"outcome":"could_not_check","note":"page did not load"}'
    res = runner.verify_login(settings, "ebay.com", run_cli=_cli_with(inner))
    assert res["state"] == "could_not_check"
    assert db.list_sessions(settings.db_path) == []   # nothing written on a non-verdict


def test_clear_stale_browser_locks(settings):
    """Stale Chromium Singleton* locks (left by a prior run's browser) are removed so
    the next run can launch — mirrors scripts/login.sh."""
    from understudy import runner
    prof = settings.profile_dir
    prof.mkdir(parents=True, exist_ok=True)
    for n in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        (prof / n).write_text("stale")
    (prof / "Cookies").write_text("keep me")   # a real profile file must survive
    runner._clear_stale_browser_locks(settings)
    assert not (prof / "SingletonLock").exists()
    assert not (prof / "SingletonCookie").exists()
    assert not (prof / "SingletonSocket").exists()
    assert (prof / "Cookies").read_text() == "keep me"
    runner._clear_stale_browser_locks(settings)   # idempotent, no error when absent


def test_run_lock_nonblocking_raises_when_held(settings):
    import pytest
    from understudy.runlock import run_lock, RunLockBusy
    with run_lock(settings):                       # hold it
        with pytest.raises(RunLockBusy):
            with run_lock(settings, blocking=False):
                pass


def test_forget_login_clears_cookies_and_health(settings):
    import sqlite3
    from understudy import runner, sessions
    from understudy.models import SessionHealth
    default = settings.profile_dir / "Default"
    default.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(default / "Cookies")
    con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, is_httponly INTEGER)")
    con.executemany("INSERT INTO cookies VALUES(?,?,?,1)",
                    [(".ebay.com", "s", "x"), ("www.ebay.com", "s", "x"), (".other.com", "s", "x")])
    con.commit(); con.close()
    db.upsert_session(settings.db_path, SessionHealth(site="ebay.com", state=SessionState.HEALTHY))
    assert runner.forget_login(settings, "ebay.com") == 2
    assert sessions.login_domains(settings.profile_dir) == {"other.com"}
    assert db.list_sessions(settings.db_path) == []


# --- token usage on the run span (telemetry only) ----------------------------------
def _capture_span(monkeypatch):
    from understudy import telemetry
    seen = []
    monkeypatch.setattr(telemetry, "emit_run",
                        lambda settings, *, name, start_monotonic, attributes: seen.append(attributes))
    return seen


def test_run_span_carries_token_counts(settings, synced_task, monkeypatch):
    seen = _capture_span(monkeypatch)
    usage = {"main-model": {"inputTokens": 10, "outputTokens": 20, "cacheReadInputTokens": 300,
                            "cacheCreationInputTokens": 40, "costUSD": 0.01}}

    def cli(argv, env, timeout):
        return 0, json.dumps({"result": '{"outcome":"no_change","summary":"x"}',
                              "total_cost_usd": 0.01, "modelUsage": usage}), ""

    run = run_task(settings, synced_task, run_cli=cli)
    assert run.status == RunStatus.NO_CHANGE
    a = seen[-1]
    assert (a["run.tokens.input"], a["run.tokens.output"]) == (10, 20)
    assert (a["run.tokens.cache_read"], a["run.tokens.cache_write"]) == (300, 40)
    assert a["llm.token_count.prompt"] == 350          # input + cache read + cache write
    assert a["llm.token_count.completion"] == 20
    assert a["llm.token_count.total"] == 370
    assert a["llm.model_name"] == "main-model"
    assert a["openinference.span.kind"] == "AGENT"
    # telemetry only: nothing new is persisted
    stored = db.recent_runs(settings.db_path, limit=1)[0]
    assert stored.tokens == {} and stored.model == ""


def test_run_span_without_usage_has_no_token_attributes(settings, synced_task, monkeypatch):
    seen = _capture_span(monkeypatch)
    run_task(settings, synced_task, run_cli=_cli_with('{"outcome":"no_change","summary":"x"}'))
    a = seen[-1]
    assert a["run.status"] == "no_change"
    assert not any(k.startswith(("run.tokens.", "llm.", "openinference.")) for k in a)

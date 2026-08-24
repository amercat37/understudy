"""Per-task `slack_mode` — mute the routine change/deliverable Slack ping for a task
while KEEPING error/needs-login alerts (option b). Mirrors `email_mode`."""
from __future__ import annotations

from understudy import db, resolve
from understudy.models import Task, TaskMode
from understudy.runner import run_task
from understudy.slack import SlackClient


def _slack(settings):
    posts = []
    return SlackClient(settings, post_fn=lambda u, p, h: (posts.append(p), (200, {"ok": True}))[1]), posts


def _cli_with(inner):
    def cli(argv, env, timeout):
        return 0, __import__("json").dumps({"result": inner, "total_cost_usd": 0.01}), ""
    return cli


def _task(settings, name, slack_mode="inherit"):
    t = Task(name=name, prompt="watch", schedule="0 * * * *", mode=TaskMode.READ,
             capabilities=["web"], slack_mode=slack_mode)
    db.upsert_task(settings.db_path, t)
    return db.get_task(settings.db_path, name)


# --------------------------------------------------------------- resolve helper
def test_slack_enabled_helper():
    class T:  # duck-typed task
        pass
    t = T()
    t.slack_mode = "never";   assert resolve.slack_enabled_for_task(None, t) is False
    t.slack_mode = "inherit"; assert resolve.slack_enabled_for_task(None, t) is True
    del t.slack_mode;         assert resolve.slack_enabled_for_task(None, t) is True  # default


# ------------------------------------------------------------------ round-trip
def test_slack_mode_round_trip(settings):
    assert _task(settings, "s-def").slack_mode == "inherit"          # default
    assert _task(settings, "s-never", "never").slack_mode == "never"  # persists


# ---------------------------------------------------- the (b) behavior at runtime
_CHANGES = ('{"outcome":"changes","summary":"1 new","changes":["New: SWE at Acme"],'
            '"state":[{"key":"acme|swe","title":"SWE at Acme","url":"http://a","attributes":{}}]}')
_BLOCKED = '{"outcome":"could_not_check","summary":"blocked","note":"hit a bot wall"}'


def test_inherit_sends_change_ping(settings):
    slack, posts = _slack(settings)
    run_task(settings, _task(settings, "s1", "inherit"), run_cli=_cli_with(_CHANGES), slack=slack)
    assert any("Acme" in str(p) or "SWE" in str(p) for p in posts), posts   # change ping went to Slack


def test_never_mutes_change_ping(settings):
    slack, posts = _slack(settings)
    run_task(settings, _task(settings, "s2", "never"), run_cli=_cli_with(_CHANGES), slack=slack)
    assert posts == []                                            # routine change ping muted


def test_never_still_alerts_on_status_problem(settings):
    """slack_mode=never mutes the ROUTINE ping only — a couldn't-check/error still pings."""
    slack, posts = _slack(settings)
    run_task(settings, _task(settings, "s3", "never"), run_cli=_cli_with(_BLOCKED), slack=slack)
    assert any("couldn't check" in str(p).lower() or "bot wall" in str(p).lower() for p in posts), posts

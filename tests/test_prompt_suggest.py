"""Tests for the prompt coach — a text-only claude -p call, CLI injected."""
from __future__ import annotations

import json
import subprocess

from understudy import prompt_suggest


def _cli_returning(payload: dict):
    """Fake run_cli that emits Claude Code's {"result": "..."} JSON wrapper."""
    def run_cli(argv, env, timeout):
        return 0, json.dumps({"result": json.dumps(payload)}), ""
    return run_cli


def test_suggest_happy_path(settings):
    run_cli = _cli_returning({"suggestion": "A crisp read-only prompt.", "notes": "tightened scope"})
    res = prompt_suggest.suggest(settings, "watch ebay for stuff", run_cli=run_cli)
    assert res.ok
    assert res.suggestion == "A crisp read-only prompt."
    assert res.notes == "tightened scope"


def test_suggest_empty_draft_short_circuits(settings):
    called = False

    def run_cli(argv, env, timeout):
        nonlocal called
        called = True
        return 0, "", ""

    res = prompt_suggest.suggest(settings, "   ", run_cli=run_cli)
    assert not res.ok
    assert not called  # never shells out for an empty prompt


def test_suggest_handles_bare_json(settings):
    # some responses aren't wrapped in {"result": ...}; parse the tail object anyway
    def run_cli(argv, env, timeout):
        return 0, 'noise before {"suggestion": "X", "notes": "y"}', ""

    res = prompt_suggest.suggest(settings, "draft", run_cli=run_cli)
    assert res.ok and res.suggestion == "X"


def test_suggest_no_json_returns_error(settings):
    def run_cli(argv, env, timeout):
        return 0, "I could not do that", ""

    res = prompt_suggest.suggest(settings, "draft", run_cli=run_cli)
    assert not res.ok and res.error


def test_suggest_cli_failure(settings):
    def run_cli(argv, env, timeout):
        return 1, "", "boom"

    res = prompt_suggest.suggest(settings, "draft", run_cli=run_cli)
    assert not res.ok and "boom" in res.error


def test_suggest_timeout(settings):
    def run_cli(argv, env, timeout):
        raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout)

    res = prompt_suggest.suggest(settings, "draft", run_cli=run_cli)
    assert not res.ok and "timed out" in res.error


def test_warns_on_third_party_write(settings):
    run_cli = _cli_returning({"suggestion": "x", "notes": "y"})
    res = prompt_suggest.suggest(settings, "check ebay and message the seller to ask if it's cellular",
                                 run_cli=run_cli)
    assert res.warnings and any("write action" in w for w in res.warnings)


def test_no_warning_for_notify_self(settings):
    run_cli = _cli_returning({"suggestion": "x", "notes": "y"})
    res = prompt_suggest.suggest(settings, "watch ebay and email me / slack me any hits",
                                 run_cli=run_cli)
    assert res.warnings == []


def test_no_warning_when_write_verb_is_negated(settings):
    """'Never bid or send a message' forbids the action — must NOT warn (T1 regression)."""
    run_cli = _cli_returning({"suggestion": "x", "notes": "y"})
    res = prompt_suggest.suggest(settings, "Watch his listings. Never bid or send a message. "
                                 "You are read only, just look.", run_cli=run_cli)
    assert res.warnings == []


def test_no_warning_for_send_a_slack_message(settings):
    """'Send a slack message …' is a self-notify, not a third-party write (T2 regression)."""
    run_cli = _cli_returning({"suggestion": "x", "notes": "y"})
    res = prompt_suggest.suggest(settings, "Find DevOps jobs over $160k. "
                                 "Send a slack message with the number of jobs found that day.",
                                 run_cli=run_cli)
    assert res.warnings == []


def test_no_warning_for_narrated_history(settings):
    """The owner recounting 'I just attempted to buy…' is context, not an instruction."""
    run_cli = _cli_returning({"suggestion": "x", "notes": "y"})
    res = prompt_suggest.suggest(settings, "I just attempted to buy an item from a seller "
                                 "who then ghosted me. Watch his store and tell me if it reappears.",
                                 run_cli=run_cli)
    assert res.warnings == []


def test_still_warns_on_genuine_multi_write(settings):
    """A real instruction to act on a third party must still warn (no over-suppression)."""
    run_cli = _cli_returning({"suggestion": "x", "notes": "y"})
    res = prompt_suggest.suggest(settings, "Find the cheapest one and message the seller, then bid on it.",
                                 run_cli=run_cli)
    labels = " ".join(res.warnings)
    assert "message a seller/third party" in labels and "bid" in labels


def test_warns_on_write_even_when_sibling_clause_is_self_notify(settings):
    """A self-notify next to a genuine write (in one sentence) must NOT suppress the
    write warning (edge-battery E12 regression)."""
    run_cli = _cli_returning({"suggestion": "x", "notes": "y"})
    res = prompt_suggest.suggest(
        settings, "Slack me the new comments, and also reply to anyone who asks about price.",
        run_cli=run_cli)
    assert any("reply to someone" in w for w in res.warnings)


def test_coach_contract_read_mode_preserves_intent_and_is_archetype_aware():
    """Regression for the T5 intent-drop finding: the read coach must NOT assume every
    task is a watch, and must forbid silently dropping goals the owner asked for."""
    c = prompt_suggest._coach_prompt(write_mode=False).lower()
    # archetype-aware, not watch-only
    assert "do not assume it is a change-watch" in c
    for kind in ("watch", "digest", "deliverable", "mcp"):
        assert kind in c
    # preserve every goal; forbid dropping / replacing with prohibitions; read-only posture
    assert "preserve every goal" in c
    assert "never drop" in c and "do not delete it" in c
    assert "read-only toward the outside world" in c
    assert "do not invent restrictions" in c


def test_coach_contract_write_mode_keeps_write_actions():
    """The write coach must keep the task's state-changing actions (not tell it to be
    read-only), and frame them through the plan->approve->execute flow."""
    c = prompt_suggest._coach_prompt(write_mode=True).lower()
    assert "write mode" in c
    assert "approve" in c and ("plans" in c or "plan" in c)
    assert "including its write actions" in c
    assert "never strip a" in c
    # still archetype-aware
    assert "do not assume it is a change-watch" in c
    # and it must NOT tell a write task to be read-only
    assert "read-only toward the outside world" not in c


def test_coach_guides_per_item_takeaways_from_the_listing():
    """A list-summary/digest task should be steered to INFER each takeaway from the
    listing (title/source) rather than opening every link — so takeaways are reliably
    delivered without a costly per-item deep read. Shared head → both modes carry it."""
    for wm in (False, True):
        c = prompt_suggest._coach_prompt(write_mode=wm).lower()
        assert "takeaway" in c
        assert "without opening each" in c
        assert "read every link" in c
        # short digests should be reported INLINE, not buried in an attachment
        assert "inline" in c and "attach" in c


def test_write_mode_suppresses_read_only_contradiction_warnings(settings):
    """In write mode, a write verb is not a contradiction — no 'refused in read-only' warning."""
    run_cli = _cli_returning({"suggestion": "x", "notes": "y"})
    res = prompt_suggest.suggest(settings, "Message the seller and buy it now.",
                                 run_cli=run_cli, write_mode=True)
    assert res.warnings == []
    # same draft in read mode DOES warn
    res_read = prompt_suggest.suggest(settings, "Message the seller and buy it now.",
                                      run_cli=run_cli, write_mode=False)
    assert res_read.warnings


def test_suggest_never_uses_api_key(settings, monkeypatch):
    """The coach must run on the subscription token, never a metered API key."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-SHOULD-NOT-LEAK")
    seen = {}

    def run_cli(argv, env, timeout):
        seen.update(env)
        return 0, json.dumps({"result": json.dumps({"suggestion": "ok"})}), ""

    prompt_suggest.suggest(settings, "draft", run_cli=run_cli)
    assert "ANTHROPIC_API_KEY" not in seen
    assert seen.get("CLAUDE_CODE_OAUTH_TOKEN") == settings.claude_oauth_token

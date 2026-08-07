"""Tests for 'chat about a task' — app-owned history, injected CLI."""
from __future__ import annotations

from understudy import chat, db, ledger


def _cli(reply="Yes, I'm watching eBay hourly."):
    def run_cli(argv, env, timeout):
        return 0, reply, ""
    return run_cli


def test_send_stores_user_and_assistant(settings, synced_task):
    reply = chat.send(settings, synced_task, "Are you monitoring this?", run_cli=_cli())
    assert reply == "Yes, I'm watching eBay hourly."
    msgs = db.list_chat_messages(settings.db_path, synced_task.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert msgs[0].content == "Are you monitoring this?"


def test_context_includes_ledger(settings, synced_task):
    ledger.save_state(settings.db_path, synced_task.id,
                     [{"key": "i1", "title": "Apple Watch SE8", "attributes": {"price": 90}}])
    ctx = chat.build_context(settings, synced_task)
    assert "Apple Watch SE8" in ctx
    assert "1 item(s) currently tracked" in ctx
    assert synced_task.prompt in ctx


def test_context_includes_tracked_field_history(settings):
    """A tracked-fields watch feeds the journaled trail so chat can discuss the trend."""
    from understudy.models import Task, TaskMode
    db.upsert_task(settings.db_path, Task(name="pricewatch", prompt="watch the price",
                   schedule="0 * * * *", mode=TaskMode.READ, capabilities=["web"],
                   tracked_fields=["price"]))
    t = db.get_task(settings.db_path, "pricewatch")
    db.append_field_history(settings.db_path, t.id, "widget", "price", "9.99", "run1")
    db.append_field_history(settings.db_path, t.id, "widget", "price", "7.49", "run2")
    ctx = chat.build_context(settings, t)
    assert "TRACKED-FIELD HISTORY" in ctx
    assert "price = 9.99" in ctx and "price = 7.49" in ctx


def test_context_omits_history_without_tracked_fields(settings, synced_task):
    assert "TRACKED-FIELD HISTORY" not in chat.build_context(settings, synced_task)


def test_history_is_fed_to_the_model(settings, synced_task):
    seen = {}

    def run_cli(argv, env, timeout):
        seen["prompt"] = argv[2]        # the -p prompt
        return 0, "ok", ""

    chat.send(settings, synced_task, "first question", run_cli=run_cli)
    chat.send(settings, synced_task, "second question", run_cli=run_cli)
    # the second call's prompt should include the first exchange
    assert "first question" in seen["prompt"]
    assert "second question" in seen["prompt"]


def test_clear_chat(settings, synced_task):
    chat.send(settings, synced_task, "hi", run_cli=_cli())
    db.clear_chat(settings.db_path, synced_task.id)
    assert db.list_chat_messages(settings.db_path, synced_task.id) == []

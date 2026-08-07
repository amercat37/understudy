"""Tests for the watch state store (hybrid Model B): save/load, prune, first_seen.

The app no longer diffs — the agent judges changes. This module just persists the
agent's reported `state` (memory + task-page display) and feeds it back next run.
"""
from __future__ import annotations

from understudy import db, ledger


def _item(key, title="", url="", **attrs):
    return {"key": key, "title": title, "url": url, "attributes": attrs}


def test_save_state_stores_the_set(settings, synced_task):
    ledger.save_state(settings.db_path, synced_task.id,
                      [_item("a", price=95), _item("b", price=50)])
    stored = ledger.load_state(settings.db_path, synced_task.id)
    assert {o.item_key for o in stored} == {"a", "b"}


def test_save_state_prunes_missing_items(settings, synced_task):
    """The agent's reported set is authoritative — items it no longer reports are
    dropped (the agent, not the app, decided they're gone)."""
    ledger.save_state(settings.db_path, synced_task.id, [_item("a"), _item("b")])
    ledger.save_state(settings.db_path, synced_task.id, [_item("a")])  # b no longer reported
    stored = {o.item_key for o in ledger.load_state(settings.db_path, synced_task.id)}
    assert stored == {"a"}
    assert db.get_observation(settings.db_path, synced_task.id, "b") is None


def test_save_state_updates_attributes(settings, synced_task):
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=95)])
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=80)])
    a = db.get_observation(settings.db_path, synced_task.id, "a")
    assert a.attributes["price"] == 80


def test_first_seen_preserved_across_updates(settings, synced_task):
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=1)])
    first = db.get_observation(settings.db_path, synced_task.id, "a").first_seen
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=2)])
    assert db.get_observation(settings.db_path, synced_task.id, "a").first_seen == first


def test_empty_state_clears_all(settings, synced_task):
    ledger.save_state(settings.db_path, synced_task.id, [_item("a"), _item("b")])
    ledger.save_state(settings.db_path, synced_task.id, [])
    assert ledger.load_state(settings.db_path, synced_task.id) == []


def test_items_without_key_ignored(settings, synced_task):
    ledger.save_state(settings.db_path, synced_task.id, [_item(""), _item("a")])
    assert {o.item_key for o in ledger.load_state(settings.db_path, synced_task.id)} == {"a"}


def test_duplicate_keys_deduped(settings, synced_task):
    ledger.save_state(settings.db_path, synced_task.id,
                      [_item("a", price=1), _item("a", price=1)])
    assert len(ledger.load_state(settings.db_path, synced_task.id)) == 1


def test_save_state_skips_non_dict_items(settings, synced_task):
    """A malformed state with non-dict entries must not crash or wipe — non-dicts
    are skipped, real dict items kept."""
    ledger.save_state(settings.db_path, synced_task.id,
                      ["a bare string", 42, None, {"key": "real", "title": "kept"}])
    stored = ledger.load_state(settings.db_path, synced_task.id)
    assert [o.item_key for o in stored] == ["real"]


def test_load_state_empty_on_fresh_task(settings, synced_task):
    assert ledger.load_state(settings.db_path, synced_task.id) == []


# ------------------------------------------------- tracked-field history (journal)
def _hist(settings, task, item_key=None, field=None):
    return db.list_field_history(settings.db_path, task.id, item_key=item_key, field=field)


def test_journal_off_by_default(settings, synced_task):
    """No tracked_fields → no history rows, ever (the zero-friction default)."""
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=95)])
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=80)])
    assert _hist(settings, synced_task) == []


def test_journal_records_first_sight_and_changes_only(settings, synced_task):
    tf = ["price"]
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=95)], tracked_fields=tf)
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=95)], tracked_fields=tf)  # unchanged
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=80)], tracked_fields=tf)  # changed
    rows = _hist(settings, synced_task, item_key="a", field="price")
    assert [r.value for r in rows] == ["80", "95"]  # newest first; the unchanged run added nothing


def test_journal_normalizes_value_types(settings, synced_task):
    """95 (int) then "95" (str) is not a change — no phantom row from type drift."""
    tf = ["price"]
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=95)], tracked_fields=tf)
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price="95")], tracked_fields=tf)
    assert len(_hist(settings, synced_task, item_key="a", field="price")) == 1


def test_journal_ignores_untracked_fields(settings, synced_task):
    tf = ["price"]
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=10, status="new")], tracked_fields=tf)
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=10, status="used")], tracked_fields=tf)
    assert [r.value for r in _hist(settings, synced_task)] == ["10"]  # status churn ignored


def test_journal_survives_pruned_item(settings, synced_task):
    """History outlives the observation — a removed item keeps its record."""
    tf = ["price"]
    ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=5)], tracked_fields=tf)
    ledger.save_state(settings.db_path, synced_task.id, [], tracked_fields=tf)  # 'a' gone
    assert db.get_observation(settings.db_path, synced_task.id, "a") is None
    assert [r.value for r in _hist(settings, synced_task, item_key="a")] == ["5"]


def test_journal_retention_cap(settings, synced_task):
    tf = ["price"]
    for p in (1, 2, 3, 4):
        ledger.save_state(settings.db_path, synced_task.id, [_item("a", price=p)],
                          tracked_fields=tf, history_keep=2)
    rows = _hist(settings, synced_task, item_key="a", field="price")
    assert [r.value for r in rows] == ["4", "3"]  # only the newest 2 kept

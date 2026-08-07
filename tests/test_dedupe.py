from understudy.dedupe import Change, classify, fingerprint
from understudy.models import Finding


def test_fingerprint_normalizes_whitespace_and_case():
    assert fingerprint("Hello   World") == fingerprint("hello world")
    assert fingerprint("  a\nb ") == fingerprint("a b")
    assert fingerprint("a") != fingerprint("b")


def test_classify_new_then_same_then_changed(settings, synced_task):
    f = Finding(task_id=synced_task.id, run_id="r1", key="item-1", title="Watch", body="$95")
    assert classify(settings.db_path, f) == Change.NEW

    # identical content on a later run → SAME (stay quiet)
    f2 = Finding(task_id=synced_task.id, run_id="r2", key="item-1", title="Watch", body="$95")
    assert classify(settings.db_path, f2) == Change.SAME

    # price dropped → CHANGED (alert)
    f3 = Finding(task_id=synced_task.id, run_id="r3", key="item-1", title="Watch", body="$80")
    assert classify(settings.db_path, f3) == Change.CHANGED


def test_classify_different_keys_are_independent(settings, synced_task):
    a = Finding(task_id=synced_task.id, run_id="r1", key="a", title="A")
    b = Finding(task_id=synced_task.id, run_id="r1", key="b", title="B")
    assert classify(settings.db_path, a) == Change.NEW
    assert classify(settings.db_path, b) == Change.NEW

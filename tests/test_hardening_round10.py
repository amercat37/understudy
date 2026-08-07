"""Round-10 deep tests: password storage security, prompt-version integrity,
session-secret stability."""
from __future__ import annotations

from understudy import appconfig, db, webauth
from understudy.models import Task, TaskMode


# ============ dashboard password storage ==============================
def test_password_is_hashed_not_plaintext_and_verifies(settings):
    appconfig.set_password(settings.db_path, "correct horse battery")
    stored = appconfig.get(settings.db_path, "dashboard_password")
    assert stored and "correct horse battery" not in stored     # never stored in the clear
    assert ":" in stored                                         # werkzeug method:salt:hash form
    assert appconfig.check_password(settings.db_path, "correct horse battery") is True
    assert appconfig.check_password(settings.db_path, "wrong") is False
    assert appconfig.check_password(settings.db_path, "") is False


def test_check_password_false_when_unset(settings):
    # no password configured -> nothing matches, including empty
    assert appconfig.password_is_set(settings.db_path) is False
    assert appconfig.check_password(settings.db_path, "") is False
    assert appconfig.check_password(settings.db_path, "anything") is False


def test_reset_password_invalidates_old(settings):
    appconfig.set_password(settings.db_path, "first-pass")
    appconfig.set_password(settings.db_path, "second-pass")
    assert appconfig.check_password(settings.db_path, "first-pass") is False
    assert appconfig.check_password(settings.db_path, "second-pass") is True


def test_session_secret_stable_and_strong(settings):
    s1 = webauth.session_secret(settings)
    s2 = webauth.session_secret(settings)
    assert s1 == s2 and len(s1) >= 32          # persisted, stable across calls
    assert s1 != "understudy" and s1.strip() == s1


# ============ prompt-version history integrity ========================
def test_prompt_versions_are_append_only_and_monotonic(settings):
    db.upsert_task(settings.db_path, Task(name="v", prompt="p1", schedule="0 * * * *"))
    t = db.get_task(settings.db_path, "v")
    # edit the prompt three times
    for p in ("p2", "p3", "p4"):
        import dataclasses
        db.upsert_task(settings.db_path, dataclasses.replace(t, prompt=p))
    versions = db.list_prompt_versions(settings.db_path, t.id)
    nums = sorted(v.version for v in versions)
    assert nums == [1, 2, 3, 4]                          # monotonic, none lost
    prompts = {v.version: v.prompt for v in versions}
    assert prompts[1] == "p1" and prompts[4] == "p4"     # every historical prompt kept
    assert db.get_task(settings.db_path, "v").prompt_version == 4


def test_unchanged_prompt_does_not_create_new_version(settings):
    import dataclasses
    db.upsert_task(settings.db_path, Task(name="w", prompt="same", schedule="0 * * * *"))
    t = db.get_task(settings.db_path, "w")
    # re-save with the SAME prompt but a different schedule -> no new prompt version
    db.upsert_task(settings.db_path, dataclasses.replace(t, schedule="*/5 * * * *"))
    assert len(db.list_prompt_versions(settings.db_path, t.id)) == 1
    assert db.get_task(settings.db_path, "w").schedule == "*/5 * * * *"   # other field updated


def test_concurrent_task_edits_do_not_collide_on_version(settings):
    """Two simultaneous edits of the same task must serialize (BEGIN IMMEDIATE),
    not raise UNIQUE(task_id, version) IntegrityError -> 500."""
    import dataclasses, threading, traceback
    db.upsert_task(settings.db_path, Task(name="race", prompt="p0", schedule="0 * * * *"))
    t = db.get_task(settings.db_path, "race")
    errs = []
    def edit(p):
        try:
            db.upsert_task(settings.db_path, dataclasses.replace(t, prompt=p))
        except Exception as e:
            errs.append("".join(traceback.format_exception_only(type(e), e)).strip())
    ths = [threading.Thread(target=edit, args=(f"p{i}",)) for i in range(6)]
    [x.start() for x in ths]; [x.join() for x in ths]
    assert not errs, errs[:2]
    nums = sorted(v.version for v in db.list_prompt_versions(settings.db_path, t.id))
    assert len(nums) == len(set(nums))                 # no duplicate version numbers


def test_format_changes_tolerates_hostile_input():
    """The agent-controlled change lines must never crash the notification builder
    (non-strings, newlines, huge values are coerced/bounded, not fatal)."""
    from understudy import notify
    subject, body = notify.format_changes("t", "", [None, 42, "New: x\nwith newline", "a" * 9000])
    assert "t" in subject
    for line in body.split("\n"):
        assert len(line) <= 3000                      # bounded, no crash

from understudy import control, db
from understudy.models import Task, TaskMode


def _add(settings, name, enabled=True):
    t = Task(name=name, prompt="p", schedule="0 * * * *", mode=TaskMode.READ,
             capabilities=["web"], enabled=enabled)
    db.upsert_task(settings.db_path, t)
    db.set_task_enabled(settings.db_path, name, enabled)


def test_pause_all_only_pauses_enabled_and_returns_names(settings):
    _add(settings, "a", enabled=True)
    _add(settings, "b", enabled=True)
    _add(settings, "c", enabled=False)  # already paused; must stay paused

    paused = control.pause_all(settings)

    assert set(paused) == {"a", "b"}
    assert db.get_task(settings.db_path, "a").enabled is False
    assert db.get_task(settings.db_path, "b").enabled is False
    assert db.get_task(settings.db_path, "c").enabled is False


def test_resume_roundtrip_restores_exactly_the_paused_set(settings):
    _add(settings, "a", enabled=True)
    _add(settings, "c", enabled=False)

    paused = control.pause_all(settings)  # -> ["a"]
    for name in paused:
        control.resume(settings, name)

    # a comes back; c (intentionally paused before login) stays paused
    assert db.get_task(settings.db_path, "a").enabled is True
    assert db.get_task(settings.db_path, "c").enabled is False


def test_resume_unknown_task_is_reported_not_raised(settings):
    res = control.resume(settings, "nope")
    assert res["ok"] is False


def test_list_tasks_reports_shape_and_last_run(settings):
    from understudy.models import Run, RunStatus
    _add(settings, "watch", enabled=True)
    t = db.get_task(settings.db_path, "watch")
    db.create_run(settings.db_path, Run(task_id=t.id, run_id="r1", status=RunStatus.OK))
    rows = control.list_tasks(settings)
    assert len(rows) == 1
    row = rows[0]
    assert row["name"] == "watch" and row["mode"] == "read" and row["enabled"] is True
    assert row["last_run"] == "ok" and "capabilities" in row


def test_list_tasks_last_run_none_without_runs(settings):
    _add(settings, "fresh", enabled=True)
    assert control.list_tasks(settings)[0]["last_run"] is None


def test_pause_and_resume_found(settings):
    _add(settings, "x", enabled=True)
    assert control.pause(settings, "x") == {"ok": True, "name": "x", "enabled": False}
    assert db.get_task(settings.db_path, "x").enabled is False
    assert control.resume(settings, "x")["enabled"] is True


def test_pause_unknown_task(settings):
    assert control.pause(settings, "ghost")["ok"] is False


def test_delete_found_and_unknown(settings):
    _add(settings, "gone", enabled=True)
    assert control.delete(settings, "gone") == {"ok": True, "name": "gone", "deleted": True}
    assert db.get_task(settings.db_path, "gone") is None
    assert control.delete(settings, "gone")["ok"] is False  # already deleted


def test_run_now_unknown_task(settings):
    assert control.run_now(settings, "ghost")["ok"] is False


def test_run_now_happy_path(settings, monkeypatch):
    from understudy.models import Run, RunStatus
    _add(settings, "r", enabled=True)
    fake = Run(task_id=1, run_id="rn7", status=RunStatus.NO_CHANGE, new_findings=0,
               summary="nothing", duration_s=1.2)
    monkeypatch.setattr("understudy.control.run_task", lambda s, t, slack=None: fake)
    monkeypatch.setattr("understudy.control.make_slack", lambda s: None)
    out = control.run_now(settings, "r")
    assert out["ok"] and out["run_id"] == "rn7" and out["status"] == "no_change"


def test_recent_runs_shape(settings):
    from understudy.models import Run, RunStatus
    _add(settings, "t", enabled=True)
    tid = db.get_task(settings.db_path, "t").id
    db.create_run(settings.db_path, Run(task_id=tid, run_id="rr", status=RunStatus.OK,
                                        summary="done"))
    rows = control.recent_runs(settings, limit=5)
    assert rows and rows[0]["run_id"] == "rr" and rows[0]["status"] == "ok"


def test_run_approved_unknown_task(settings):
    out = control.run_approved(settings, "ghost")
    assert out["ok"] is False and out["count"] == 0


def test_run_approved_no_approved_actions_is_noop(settings):
    _add(settings, "w", enabled=True)
    out = control.run_approved(settings, "w")
    assert out["ok"] is False and out["count"] == 0


def test_run_approved_runs_the_approved_batch(settings, monkeypatch):
    from understudy.models import PendingAction, PendingActionStatus, Run, RunStatus
    _add(settings, "w", enabled=True)
    t = db.get_task(settings.db_path, "w")
    # one approved action awaiting the deliberate execute pass
    aid = db.create_pending_action(settings.db_path, PendingAction(
        task_id=t.id, run_id="r0", capability="slack_write", description="post a note"))
    db.decide_pending_action(settings.db_path, aid, PendingActionStatus.APPROVED)

    seen = {}
    fake = Run(task_id=t.id, run_id="ex1", status=RunStatus.OK, summary="done")

    def fake_exec(s, task, run, slack=None, run_approved=False):
        seen["run_approved"] = run_approved
        seen["task"] = task.name
        return fake

    monkeypatch.setattr("understudy.control.create_pending_run", lambda s, task: fake)
    monkeypatch.setattr("understudy.control.execute_run", fake_exec)
    monkeypatch.setattr("understudy.control.make_slack", lambda s: None)

    out = control.run_approved(settings, "w")
    assert out["ok"] and out["run_id"] == "ex1" and out["count"] == 1
    assert seen["run_approved"] is True   # the deliberate confirm-before-irreversible pass
    assert seen["task"] == "w"


# --- delete also removes the task's working folder (data/tasks/<id>/) ---------------
from understudy.runlock import run_lock  # noqa: E402


def _folder(settings, task_id, files=("out/resume.docx",)):
    f = settings.tasks_dir / str(task_id)
    for rel in files:
        (f / rel).parent.mkdir(parents=True, exist_ok=True)
        (f / rel).write_text("x")
    return f


def test_delete_removes_the_task_folder_only(settings):
    _add(settings, "gone", enabled=True)
    _add(settings, "kept", enabled=True)
    gone = _folder(settings, db.get_task(settings.db_path, "gone").id)
    kept = _folder(settings, db.get_task(settings.db_path, "kept").id)
    assert control.delete(settings, "gone") == {"ok": True, "name": "gone", "deleted": True}
    assert not gone.exists()
    assert (kept / "out" / "resume.docx").exists()          # other tasks untouched
    assert db.get_task(settings.db_path, "kept") is not None


def test_delete_without_a_folder_is_fine(settings):
    _add(settings, "nofolder", enabled=True)
    assert control.delete(settings, "nofolder")["ok"] is True
    assert db.get_task(settings.db_path, "nofolder") is None


def test_delete_refused_while_a_run_is_in_progress(settings):
    _add(settings, "busy", enabled=True)
    folder = _folder(settings, db.get_task(settings.db_path, "busy").id)
    with run_lock(settings):                                 # a run holds the lock
        res = control.delete(settings, "busy")
    assert res["ok"] is False and res["busy"] is True and "in progress" in res["error"]
    assert db.get_task(settings.db_path, "busy") is not None  # nothing deleted
    assert folder.exists()
    assert control.delete(settings, "busy")["ok"] is True     # lock free -> deletes


def test_delete_never_follows_a_symlinked_folder(settings, tmp_path):
    _add(settings, "linked", enabled=True)
    outside = tmp_path / "outside"
    (outside / "keep.txt").parent.mkdir(parents=True)
    (outside / "keep.txt").write_text("precious")
    settings.tasks_dir.mkdir(parents=True, exist_ok=True)
    (settings.tasks_dir / str(db.get_task(settings.db_path, "linked").id)).symlink_to(outside)
    assert control.delete(settings, "linked")["ok"] is True
    assert (outside / "keep.txt").read_text() == "precious"  # target untouched


def test_remove_task_folder_rejects_bad_ids(settings):
    settings.tasks_dir.mkdir(parents=True, exist_ok=True)
    (settings.tasks_dir / "0").mkdir()
    for bad in (None, 0, -1, True, "1", "../x", 1.0):
        assert control._remove_task_folder(settings, bad) is False
    assert (settings.tasks_dir / "0").exists()

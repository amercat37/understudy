"""Unit coverage for runner's context/staging/deliverable helpers — the per-run plumbing
that assembles asset context, stages binary inputs for the sandbox, and persists produced
files. Exercised directly (no agent invocation needed)."""
from __future__ import annotations

import base64

from understudy import db, runner
from understudy.models import Asset, Deliverable, Run, RunStatus


def _bind_asset(settings, task, asset: Asset):
    db.upsert_asset(settings.db_path, asset)
    names = db.list_task_assets(settings.db_path, task.id)
    db.set_task_assets(settings.db_path, task.id, list(names) + [asset.name])


# --- _asset_context ---------------------------------------------------------------

def test_asset_context_empty_when_nothing_bound(settings, synced_task):
    assert runner._asset_context(settings, synced_task) == ""


def test_asset_context_inlines_bound_text_asset(settings, synced_task):
    _bind_asset(settings, synced_task, Asset(name="catalog", kind="document",
                                             content="ITEM A\nITEM B"))
    ctx = runner._asset_context(settings, synced_task)
    assert "REFERENCE MATERIAL" in ctx
    assert "asset: catalog" in ctx and "ITEM A" in ctx


def test_asset_context_warns_on_oversized_asset(settings, synced_task, caplog):
    _bind_asset(settings, synced_task, Asset(name="huge", kind="document",
                                             content="x" * 200_001))
    with caplog.at_level("WARNING", logger="understudy.runner"):
        ctx = runner._asset_context(settings, synced_task)
    assert len(ctx) > 200_000
    assert any("inlines" in r.getMessage() for r in caplog.records)


# --- _stage_document_inputs -------------------------------------------------------

def test_stage_inputs_includes_binary_asset_bytes(settings, synced_task):
    raw = b"\x50\x4b\x03\x04 fake docx bytes"
    _bind_asset(settings, synced_task, Asset(name="resume.docx", kind="document",
                                             content="extracted text",
                                             blob=base64.b64encode(raw).decode(),
                                             content_type="application/vnd.openxmlformats"))
    staged = runner._stage_document_inputs(settings, synced_task)
    assert len(staged) == 1
    assert staged[0]["name"] == "resume.docx" and staged[0]["data"] == raw


def test_stage_inputs_skips_text_only_assets(settings, synced_task):
    # a text asset (no blob) is inlined as context, never staged as a file
    _bind_asset(settings, synced_task, Asset(name="notes", kind="document", content="hi"))
    assert runner._stage_document_inputs(settings, synced_task) == []


# --- _save_produced_files (sandbox ./out files → deliverables) --------------------

def _run(task):
    return Run(task_id=task.id, run_id="delivrun", status=RunStatus.OK)


def test_save_produced_text_file(settings, synced_task):
    saved = runner._save_produced_files(settings, synced_task, _run(synced_task),
                                        [{"name": "summary.txt", "data": b"hello world"}])
    assert len(saved) == 1
    d = db.get_deliverable(settings.db_path, saved[0].id)
    assert d.name == "summary.txt" and d.content == "hello world" and not d.blob


def test_save_produced_binary_file(settings, synced_task):
    raw = b"\x89PNG fake"
    saved = runner._save_produced_files(settings, synced_task, _run(synced_task),
                                        [{"name": "chart.png", "data": raw, "is_binary": True}])
    d = db.get_deliverable(settings.db_path, saved[0].id)
    assert d.blob and base64.b64decode(d.blob) == raw
    assert d.content == "" and d.content_type


def test_save_produced_empty_list(settings, synced_task):
    assert runner._save_produced_files(settings, synced_task, _run(synced_task), []) == []

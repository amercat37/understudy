"""Tests for the persistent catalog ("tracked collection") feature.

Covers the whole opt-in, additive sidecar: the DB DAO, the `catalog.save_catalog`
lifecycle (dedup / gone-keep / revive / owner-field preservation), the conditional
agent-prompt block, the runner wiring (upsert on success, skipped when off, never
disturbs the run, ignored on a failed load), and the web routes (form round-trip,
owner annotation, ownership guard, detail render). Like the tracked-field journal it
mirrors, it must NEVER affect change detection or alerts.
"""
from __future__ import annotations

import json

import pytest

from understudy import appconfig, catalog, db, safety
from understudy.models import RunStatus, Task, TaskMode
from understudy.runner import run_task
from understudy.slack import SlackClient
from understudy.web import create_app


# --------------------------------------------------------------------- helpers
def _item(key, title="", url="", **attrs):
    return {"key": key, "title": title, "url": url, "attributes": attrs}


@pytest.fixture
def catalog_task(settings) -> Task:
    """A synced catalog task in AGENT-KEY mode (no identity fields) — exercises the
    fallback path where the agent's own `key` is used verbatim."""
    t = Task(name="jobs", prompt="find jobs", schedule="0 9 * * *",
             mode=TaskMode.READ, capabilities=["web"], catalog=True,
             catalog_identity=[], tracked_fields=["source", "company", "salary"])
    db.upsert_task(settings.db_path, t)
    return db.get_task(settings.db_path, "jobs")


@pytest.fixture
def identity_task(settings) -> Task:
    """A synced catalog task with DETERMINISTIC identity keying on company + title."""
    t = Task(name="jobs-id", prompt="find jobs", schedule="0 9 * * *",
             mode=TaskMode.READ, capabilities=["web"], catalog=True,
             catalog_identity=["company", "title"],
             tracked_fields=["source", "company", "salary"])
    db.upsert_task(settings.db_path, t)
    return db.get_task(settings.db_path, "jobs-id")


def _keys(settings, tid, **kw):
    return {c.item_key: c for c in db.list_catalog_items(settings.db_path, tid, **kw)}


# ----------------------------------------------------------- task field round-trip
def test_task_catalog_fields_round_trip(settings):
    t = Task(name="j", prompt="p", schedule="0 9 * * *",
             catalog=True, catalog_identity=["company", "title"])
    db.upsert_task(settings.db_path, t)
    got = db.get_task(settings.db_path, "j")
    assert got.catalog is True
    assert got.catalog_identity == ["company", "title"]


def test_task_catalog_defaults_off(settings, synced_task):
    """A task that never mentions the catalog is opted out — the zero-friction default."""
    assert synced_task.catalog is False
    assert synced_task.catalog_identity == []


def test_task_catalog_toggle_persists_on_edit(settings, catalog_task):
    catalog_task.catalog = False
    db.upsert_task(settings.db_path, catalog_task)
    assert db.get_task(settings.db_path, "jobs").catalog is False


# -------------------------------------------------------------- save_catalog core
def test_save_catalog_inserts_new(settings, catalog_task):
    new, ref, gone = catalog.save_catalog(
        settings.db_path, catalog_task.id,
        [_item("acme|swe", "SWE", company="Acme"), _item("beta|np", "NP", company="Beta")],
        run_id="r1")
    assert (new, ref, gone) == (2, 0, 0)
    assert set(_keys(settings, catalog_task.id)) == {"acme|swe", "beta|np"}


def test_save_catalog_refresh_updates_fields_keeps_first_seen(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a", company="Acme", salary="150k")])
    first = _keys(settings, catalog_task.id)["a"].first_seen
    new, ref, gone = catalog.save_catalog(settings.db_path, catalog_task.id,
                                          [_item("a", company="Acme", salary="160k")])
    assert (new, ref, gone) == (0, 1, 0)
    a = _keys(settings, catalog_task.id)["a"]
    assert a.fields["salary"] == "160k"      # agent field refreshed
    assert a.first_seen == first             # first_seen stable


def test_save_catalog_marks_gone_but_keeps_row(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a"), _item("b")])
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a")])  # b dropped off
    items = _keys(settings, catalog_task.id)
    assert set(items) == {"a", "b"}          # b KEPT (not pruned like the ledger)
    assert items["b"].status == "gone"
    assert items["a"].status == "active"


def test_save_catalog_revives_gone_item_keeping_first_seen(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a")])
    fs = _keys(settings, catalog_task.id)["a"].first_seen
    catalog.save_catalog(settings.db_path, catalog_task.id, [])          # a → gone
    assert _keys(settings, catalog_task.id)["a"].status == "gone"
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a")])  # a returns
    a = _keys(settings, catalog_task.id)["a"]
    assert a.status == "active"
    assert a.first_seen == fs                # revived, first_seen kept


def test_owner_fields_preserved_across_runs(settings, catalog_task):
    """THE core invariant: a run never clobbers the owner's status/notes."""
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a", company="Acme")])
    item = _keys(settings, catalog_task.id)["a"]
    db.set_catalog_owner(settings.db_path, item.id, owner_status="applied", owner_notes="ref by X")
    # a later run refreshes the same item + marks another gone — owner fields must survive both
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a", company="Acme", salary="9")])
    catalog.save_catalog(settings.db_path, catalog_task.id, [])   # a → gone
    a = _keys(settings, catalog_task.id)["a"]
    assert a.owner_status == "applied"
    assert a.owner_notes == "ref by X"
    assert a.status == "gone"                # agent columns still update around them


def test_save_catalog_dedup_within_run(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a"), _item("a")])
    assert list(_keys(settings, catalog_task.id)) == ["a"]


def test_save_catalog_skips_keyless_and_non_dict(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id,
                         ["bare", 7, None, _item(""), _item("real", "kept")])
    assert list(_keys(settings, catalog_task.id)) == ["real"]


def test_save_catalog_coerces_non_dict_attributes(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id,
                         [{"key": "a", "title": "t", "attributes": "notadict"}])
    assert _keys(settings, catalog_task.id)["a"].fields == {"value": "notadict"}


def test_empty_state_marks_all_gone_none_deleted(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a"), _item("b")])
    new, ref, gone = catalog.save_catalog(settings.db_path, catalog_task.id, [])
    assert gone == 2
    assert db.count_catalog_items(settings.db_path, catalog_task.id) == 2   # kept
    assert db.count_catalog_items(settings.db_path, catalog_task.id, status="active") == 0


# ------------------------------------------------------------------- DAO helpers
def test_count_and_status_filter(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a"), _item("b")])
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a")])
    assert db.count_catalog_items(settings.db_path, catalog_task.id) == 2
    assert db.count_catalog_items(settings.db_path, catalog_task.id, status="active") == 1
    assert db.count_catalog_items(settings.db_path, catalog_task.id, status="gone") == 1
    assert [c.item_key for c in db.list_catalog_items(settings.db_path, catalog_task.id, status="gone")] == ["b"]


def test_get_catalog_item_and_by_key(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a", "Title A")])
    by_key = db.get_catalog_item_by_key(settings.db_path, catalog_task.id, "a")
    assert by_key.title == "Title A"
    assert db.get_catalog_item(settings.db_path, by_key.id).item_key == "a"
    assert db.get_catalog_item(settings.db_path, 999999) is None


def test_set_catalog_owner_partial_updates(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a")])
    iid = _keys(settings, catalog_task.id)["a"].id
    db.set_catalog_owner(settings.db_path, iid, owner_status="applied")   # notes untouched
    assert db.get_catalog_item(settings.db_path, iid).owner_status == "applied"
    assert db.get_catalog_item(settings.db_path, iid).owner_notes == ""
    db.set_catalog_owner(settings.db_path, iid, owner_notes="hi")         # status untouched
    assert db.get_catalog_item(settings.db_path, iid).owner_status == "applied"
    assert db.get_catalog_item(settings.db_path, iid).owner_notes == "hi"


def test_catalog_scoped_per_task(settings, catalog_task):
    other = Task(name="other", prompt="p", schedule="0 9 * * *", catalog=True)
    db.upsert_task(settings.db_path, other)
    oid = db.get_task(settings.db_path, "other").id
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a")])
    catalog.save_catalog(settings.db_path, oid, [_item("b")])
    assert list(_keys(settings, catalog_task.id)) == ["a"]
    assert list(_keys(settings, oid)) == ["b"]


def test_catalog_cascade_deletes_with_task(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a")])
    db.delete_task(settings.db_path, "jobs")
    assert db.count_catalog_items(settings.db_path, catalog_task.id) == 0


def test_catalog_table_has_no_forbidden_columns(settings):
    cols = {r["name"] for r in db.connect(settings.db_path).execute("PRAGMA table_info(catalog_items)")}
    assert not (cols & db.FORBIDDEN_COLUMNS)


# ------------------------------------------------------------- agent prompt block
def test_prompt_has_catalog_block_only_when_enabled(settings):
    on = Task(name="a", prompt="p", schedule="0 9 * * *", catalog=True,
              catalog_identity=["company", "title"])
    off = Task(name="b", prompt="p", schedule="0 9 * * *", catalog=False)
    p_on = safety.system_preamble(settings, on)
    p_off = safety.system_preamble(settings, off)
    assert "TRACKED COLLECTION" in p_on
    assert "company, title" in p_on           # the identity fields are named for the agent
    assert "TRACKED COLLECTION" not in p_off  # zero change to a non-catalog task's prompt


def test_prompt_catalog_block_without_identity(settings):
    t = Task(name="a", prompt="p", schedule="0 9 * * *", catalog=True)  # no identity fields
    p = safety.system_preamble(settings, t)
    assert "TRACKED COLLECTION" in p
    assert "real-world identity" in p         # agent-key fallback wording


# ------------------------------------------------------------- runner integration
def _wrapped(inner: str) -> str:
    return json.dumps({"result": inner, "total_cost_usd": 0.01})


def _cli_with(inner: str):
    def cli(argv, env, timeout):
        return 0, _wrapped(inner), ""
    return cli


def _slack(settings):
    posts = []
    return SlackClient(settings, post_fn=lambda u, p, h: (posts.append(p), (200, {"ok": True}))[1]), posts


def test_runner_upserts_catalog_on_success(settings, catalog_task):
    inner = ('{"outcome":"changes","summary":"1 new","changes":["New: SWE at Acme"],'
             '"state":[{"key":"acme|swe","title":"SWE at Acme","url":"http://a",'
             '"attributes":{"company":"Acme","source":"remoteok","salary":"150k"}}]}')
    slack, _ = _slack(settings)
    run = run_task(settings, catalog_task, run_cli=_cli_with(inner), slack=slack)
    assert run.status == RunStatus.OK
    items = _keys(settings, catalog_task.id)
    assert set(items) == {"acme|swe"}
    assert items["acme|swe"].fields["salary"] == "150k"
    assert items["acme|swe"].last_run_id == run.run_id


def test_runner_no_catalog_when_disabled(settings, synced_task):
    """A non-catalog task never writes catalog rows (opt-in)."""
    inner = '{"outcome":"no_change","state":[{"key":"x","title":"X","attributes":{}}]}'
    slack, _ = _slack(settings)
    run_task(settings, synced_task, run_cli=_cli_with(inner), slack=slack)
    assert db.count_catalog_items(settings.db_path, synced_task.id) == 0


def test_runner_catalog_failure_does_not_break_run(settings, catalog_task, monkeypatch):
    """The sidecar is best-effort: if save_catalog raises, the run still succeeds and
    still reports its change (proving the catalog can never take down a run)."""
    def boom(*a, **k):
        raise RuntimeError("catalog exploded")
    monkeypatch.setattr(catalog, "save_catalog", boom)
    inner = ('{"outcome":"changes","summary":"1","changes":["New: X"],'
             '"state":[{"key":"x","title":"X","attributes":{}}]}')
    slack, _ = _slack(settings)
    run = run_task(settings, catalog_task, run_cli=_cli_with(inner), slack=slack)
    assert run.status == RunStatus.OK        # run unaffected
    assert run.new_findings == 1             # change still reported


def test_runner_could_not_check_leaves_catalog_untouched(settings, catalog_task):
    """A failed load must not disturb the catalog (no false gone-marking)."""
    ok = ('{"outcome":"changes","summary":"1","changes":["New: X"],'
          '"state":[{"key":"x","title":"X","attributes":{}}]}')
    slack, _ = _slack(settings)
    run_task(settings, catalog_task, run_cli=_cli_with(ok), slack=slack)
    assert db.count_catalog_items(settings.db_path, catalog_task.id, status="active") == 1
    # now a run that couldn't observe — carries no state
    cnc = '{"outcome":"could_not_check","note":"site down"}'
    run_task(settings, catalog_task, run_cli=_cli_with(cnc), slack=slack)
    items = _keys(settings, catalog_task.id)
    assert items["x"].status == "active"     # NOT marked gone by the failed run
    assert db.count_catalog_items(settings.db_path, catalog_task.id) == 1


# --------------------------------------------------------------------- web routes
@pytest.fixture
def client(settings, synced_task):
    appconfig.set_password(settings.db_path, "supersecret")
    app = create_app(settings)
    app.config["TESTING"] = True
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["auth"] = True
    return c


def test_new_task_form_saves_catalog(settings, client):
    r = client.post("/task/new", data={
        "name": "jobsearch", "prompt": "find jobs", "schedule": "0 9 * * *",
        "mode": "read", "catalog": "1",
        "catalog_identity": ["company", "title"],   # the picker posts a list
        "tracked_fields": "source, company, salary",
    }, follow_redirects=True)
    assert r.status_code == 200
    t = db.get_task(settings.db_path, "jobsearch")
    assert t.catalog is True
    assert t.catalog_identity == ["company", "title"]
    assert t.tracked_fields == ["source", "company", "salary"]


def test_new_task_form_identity_must_be_subset_of_tracked(settings, client):
    """The picker can't smuggle in a field the agent won't report: an identity field
    that isn't a tracked field (or title/url) is dropped server-side."""
    client.post("/task/new", data={
        "name": "jobsub", "prompt": "p", "schedule": "0 9 * * *", "mode": "read",
        "catalog": "1", "tracked_fields": "company",
        "catalog_identity": ["company", "title", "salary_bogus"],  # salary_bogus not tracked
    }, follow_redirects=True)
    t = db.get_task(settings.db_path, "jobsub")
    assert t.catalog_identity == ["company", "title"]   # bogus one dropped; title always allowed


def test_new_task_without_catalog_checkbox_is_off(settings, client):
    client.post("/task/new", data={
        "name": "plain", "prompt": "p", "schedule": "0 9 * * *", "mode": "read",
    }, follow_redirects=True)
    assert db.get_task(settings.db_path, "plain").catalog is False


def test_edit_catalog_item_sets_owner_fields(settings, client, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a", "SWE")])
    iid = _keys(settings, catalog_task.id)["a"].id
    r = client.post(f"/task/jobs/catalog/{iid}/edit",
                    data={"owner_status": "applied", "owner_notes": "referred"},
                    follow_redirects=True)
    assert r.status_code == 200
    item = db.get_catalog_item(settings.db_path, iid)
    assert item.owner_status == "applied"
    assert item.owner_notes == "referred"


def test_edit_catalog_item_rejects_cross_task_id(settings, client, catalog_task):
    """An item id belonging to another task must not be editable via this task's URL."""
    other = Task(name="other", prompt="p", schedule="0 9 * * *", catalog=True)
    db.upsert_task(settings.db_path, other)
    oid = db.get_task(settings.db_path, "other").id
    catalog.save_catalog(settings.db_path, oid, [_item("z")])
    foreign = db.get_catalog_item_by_key(settings.db_path, oid, "z")
    r = client.post(f"/task/jobs/catalog/{foreign.id}/edit",
                    data={"owner_status": "hacked"}, follow_redirects=False)
    assert r.status_code == 404
    assert db.get_catalog_item(settings.db_path, foreign.id).owner_status == ""  # untouched


def test_edit_catalog_item_requires_auth(settings, catalog_task):
    appconfig.set_password(settings.db_path, "supersecret")
    app = create_app(settings)
    app.config["TESTING"] = True
    anon = app.test_client()
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("a")])
    iid = _keys(settings, catalog_task.id)["a"].id
    r = anon.post(f"/task/jobs/catalog/{iid}/edit", data={"owner_status": "x"},
                  follow_redirects=False)
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert db.get_catalog_item(settings.db_path, iid).owner_status == ""  # not applied


def test_task_detail_renders_catalog_section(settings, client, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id,
                         [_item("acme|swe", "SWE at Acme", company="Acme")])
    r = client.get("/task/jobs")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "Catalog" in body
    assert "SWE at Acme" in body


def test_task_detail_no_catalog_section_when_off(settings, client, synced_task):
    r = client.get("/task/ebay-messages")
    assert r.status_code == 200
    assert 'id="catalog"' not in r.get_data(as_text=True)


# ------------------------------------------- deterministic identity keying (Fix B)
def test_identity_key_is_deterministic_across_agent_key_churn(settings, identity_task):
    idf = identity_task.catalog_identity
    catalog.save_catalog(settings.db_path, identity_task.id,
                         [{"key": "r1a", "title": "SWE", "attributes": {"company": "Acme"}}],
                         identity_fields=idf)
    catalog.save_catalog(settings.db_path, identity_task.id,
                         [{"key": "r2-DIFFERENT", "title": "SWE", "attributes": {"company": "Acme"}}],
                         identity_fields=idf)
    items = _keys(settings, identity_task.id)
    assert list(items) == ["acme|swe"]     # one row despite different agent keys; normalized


def test_identity_key_normalizes_punctuation_and_case(settings, identity_task):
    idf = identity_task.catalog_identity
    catalog.save_catalog(settings.db_path, identity_task.id,
                         [{"key": "1", "title": "Senior SWE", "attributes": {"company": "Acme, Inc."}}],
                         identity_fields=idf)
    catalog.save_catalog(settings.db_path, identity_task.id,
                         [{"key": "2", "title": "senior  swe", "attributes": {"company": "ACME Inc"}}],
                         identity_fields=idf)
    assert db.count_catalog_items(settings.db_path, identity_task.id) == 1   # collapsed


def test_identity_missing_field_falls_back_to_agent_key(settings, identity_task):
    # item lacks 'company' → can't build a full identity key → uses the agent's key
    catalog.save_catalog(settings.db_path, identity_task.id,
                         [{"key": "agent-xyz", "title": "SWE", "attributes": {}}],
                         identity_fields=identity_task.catalog_identity)
    assert "agent-xyz" in _keys(settings, identity_task.id)


def test_no_identity_uses_agent_key(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id,
                         [{"key": "literal-key", "title": "X", "attributes": {"company": "Acme"}}],
                         identity_fields=catalog_task.catalog_identity)   # [] → agent key
    assert "literal-key" in _keys(settings, catalog_task.id)


def test_disappear_reappear_merges_back_with_identity(settings, identity_task):
    """THE reason for Fix B: a job that drops off and returns re-attaches to its row
    (keeping owner annotations), even though the agent re-keys it differently."""
    idf = identity_task.catalog_identity
    catalog.save_catalog(settings.db_path, identity_task.id,
                         [{"key": "a1", "title": "SWE", "attributes": {"company": "Acme"}}],
                         identity_fields=idf)
    item = _keys(settings, identity_task.id)["acme|swe"]
    db.set_catalog_owner(settings.db_path, item.id, owner_status="applied")
    fs = item.first_seen
    catalog.save_catalog(settings.db_path, identity_task.id, [], identity_fields=idf)  # → gone
    assert _keys(settings, identity_task.id)["acme|swe"].status == "gone"
    catalog.save_catalog(settings.db_path, identity_task.id,        # returns, totally new agent key
                         [{"key": "WILDLY-DIFFERENT", "title": "SWE", "attributes": {"company": "Acme"}}],
                         identity_fields=idf)
    items = _keys(settings, identity_task.id)
    assert list(items) == ["acme|swe"]              # no duplicate row
    back = items["acme|swe"]
    assert back.status == "active" and back.owner_status == "applied" and back.first_seen == fs


def test_different_company_same_title_are_distinct(settings, identity_task):
    idf = identity_task.catalog_identity
    catalog.save_catalog(settings.db_path, identity_task.id, [
        {"key": "1", "title": "SWE", "attributes": {"company": "Acme"}},
        {"key": "2", "title": "SWE", "attributes": {"company": "Beta"}},
    ], identity_fields=idf)
    assert set(_keys(settings, identity_task.id)) == {"acme|swe", "beta|swe"}


def test_runner_passes_identity_for_deterministic_dedup(settings, identity_task):
    r1 = ('{"outcome":"changes","summary":"1","changes":["New"],'
          '"state":[{"key":"agentkey-1","title":"SWE","attributes":{"company":"Acme","source":"x"}}]}')
    r2 = ('{"outcome":"changes","summary":"1","changes":["New"],'
          '"state":[{"key":"WILDLY-DIFFERENT","title":"SWE","attributes":{"company":"Acme","source":"y"}}]}')
    slack, _ = _slack(settings)
    run_task(settings, identity_task, run_cli=_cli_with(r1), slack=slack)
    run_task(settings, identity_task, run_cli=_cli_with(r2), slack=slack)
    items = _keys(settings, identity_task.id)
    assert list(items) == ["acme|swe"]      # runner threaded identity → deduped across runs


# --------------------------------------------------------------- retention (prune)
def _backdate(settings, tid, key, days):
    import datetime as _dt
    old = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.cursor(settings.db_path) as cur:
        cur.execute("UPDATE catalog_items SET last_seen=? WHERE task_id=? AND item_key=?",
                    (old, tid, key))


def test_prune_removes_old_gone_keeps_active_and_recent(settings, catalog_task):
    tid = catalog_task.id
    catalog.save_catalog(settings.db_path, tid,
                         [_item("active1"), _item("gone-old"), _item("gone-recent")])
    catalog.save_catalog(settings.db_path, tid, [_item("active1")])   # the other two → gone
    _backdate(settings, tid, "gone-old", 200)                         # older than 90d
    removed = db.prune_catalog(settings.db_path, tid, 90)
    remaining = set(_keys(settings, tid))
    assert removed == 1
    assert remaining == {"active1", "gone-recent"}                    # only old+gone+unannotated pruned


def test_prune_never_touches_annotated(settings, catalog_task):
    tid = catalog_task.id
    catalog.save_catalog(settings.db_path, tid, [_item("x")])
    iid = _keys(settings, tid)["x"].id
    db.set_catalog_owner(settings.db_path, iid, owner_notes="I applied 8/9")
    catalog.save_catalog(settings.db_path, tid, [])                   # x → gone
    _backdate(settings, tid, "x", 500)                               # ancient
    assert db.prune_catalog(settings.db_path, tid, 90) == 0           # annotated → protected
    assert db.count_catalog_items(settings.db_path, tid) == 1


def test_prune_zero_keeps_everything(settings, catalog_task):
    tid = catalog_task.id
    catalog.save_catalog(settings.db_path, tid, [_item("a")])
    catalog.save_catalog(settings.db_path, tid, [])                   # a → gone
    _backdate(settings, tid, "a", 999)
    assert db.prune_catalog(settings.db_path, tid, 0) == 0            # 0 = keep forever
    assert db.count_catalog_items(settings.db_path, tid) == 1


def test_catalog_retention_config_default_and_override(settings):
    assert appconfig.catalog_retention_days(settings.db_path, settings) == 90
    appconfig.set_catalog_retention_days(settings.db_path, 120)
    assert appconfig.catalog_retention_days(settings.db_path, settings) == 120


# ------------------------------------------- dedup feed-back (_catalog_context) ----
# The catalog is now READ back into the run context so a task never re-surfaces an
# item it has already shown. These cover the formatter + the runner wiring.
from understudy.runner import _catalog_context


def test_catalog_context_lists_shown_items(settings, identity_task):
    catalog.save_catalog(settings.db_path, identity_task.id,
                         [_item("k1", title="Staff SRE", company="Acme"),
                          _item("k2", title="Platform Eng", company="Globex")],
                         identity_fields=identity_task.catalog_identity)
    ctx = _catalog_context(settings, identity_task)
    assert "ALREADY SHOWN" in ctx
    assert "Staff SRE @ Acme" in ctx
    assert "Platform Eng @ Globex" in ctx


def test_catalog_context_empty_when_catalog_off(settings, synced_task):
    assert _catalog_context(settings, synced_task) == ""


def test_catalog_context_empty_when_no_items(settings, catalog_task):
    assert _catalog_context(settings, catalog_task) == ""


def test_catalog_context_item_without_company(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id,
                         [_item("k1", title="DevOps Engineer")])  # no company attribute
    ctx = _catalog_context(settings, catalog_task)
    assert "DevOps Engineer" in ctx
    assert "DevOps Engineer @" not in ctx        # no trailing "@ <company>"


def test_catalog_context_includes_gone_items(settings, catalog_task):
    # once shown, never re-shown — even after the item drops off the live search.
    catalog.save_catalog(settings.db_path, catalog_task.id, [_item("k1", title="Gone Role")])
    catalog.save_catalog(settings.db_path, catalog_task.id, [])   # k1 → gone (kept)
    ctx = _catalog_context(settings, catalog_task)
    assert "Gone Role" in ctx


def test_catalog_context_caps_long_list_and_notes_it(settings, catalog_task):
    catalog.save_catalog(settings.db_path, catalog_task.id,
                         [_item(f"k{i}", title=f"Role {i}", company="Co") for i in range(305)])
    ctx = _catalog_context(settings, catalog_task)
    assert ctx.count("- Role") == 300           # capped
    assert "most-recent shown" in ctx           # truncation disclosed, not silent


def test_run_feeds_catalog_exclusion_to_agent(settings, identity_task):
    """End-to-end wiring: after a run catalogs an item, the NEXT run's agent prompt
    carries the 'already shown' exclusion for it."""
    slack, _ = _slack(settings)
    inner = ('{"outcome":"changes","summary":"1","changes":["New: Staff SRE at Acme"],'
             '"state":[{"key":"acme|staff sre","title":"Staff SRE","url":"http://a",'
             '"attributes":{"company":"Acme","source":"linkedin"}}]}')
    run_task(settings, identity_task, run_cli=_cli_with(inner), slack=slack)   # run 1: catalogs it
    seen = {}
    def cap_cli(argv, env, timeout):
        seen["argv"] = " ".join(argv)
        return 0, _wrapped('{"outcome":"no_change","summary":"ok"}'), ""
    run_task(settings, identity_task, run_cli=cap_cli, slack=slack)            # run 2: capture prompt
    assert "ALREADY SHOWN" in seen["argv"]
    assert "Staff SRE @ Acme" in seen["argv"]


def test_run_no_catalog_context_when_disabled(settings, synced_task):
    """A non-catalog task's prompt never carries the exclusion block."""
    slack, _ = _slack(settings)
    seen = {}
    def cap_cli(argv, env, timeout):
        seen["argv"] = " ".join(argv)
        return 0, _wrapped('{"outcome":"no_change","summary":"ok"}'), ""
    run_task(settings, synced_task, run_cli=cap_cli, slack=slack)
    assert "ALREADY SHOWN" not in seen["argv"]

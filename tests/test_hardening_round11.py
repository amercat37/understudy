"""Round-11 deep tests: email port coercion (no settings-page lockout) and the
findings fingerprint field-boundary fix."""
from __future__ import annotations

from understudy import appconfig, db, dedupe, resolve
from understudy.models import Finding, Task


def test_email_config_tolerates_unicode_digit_port(settings):
    # str.isdigit() is True for '²' but int('²') raises — must not crash /settings
    appconfig.set(settings.db_path, "email_smtp_port", "²")
    cfg = resolve.email_config(settings)
    assert cfg["port"] == settings.email_smtp_port      # fell back to default
    appconfig.set(settings.db_path, "email_smtp_port", "2525")
    assert resolve.email_config(settings)["port"] == 2525   # a real port still works


def test_set_email_rejects_non_numeric_port(settings):
    import dataclasses
    from understudy.web import create_app
    s = dataclasses.replace(settings, csrf_enabled=False)
    appconfig.set_password(s.db_path, "pw")
    app = create_app(s); app.config["TESTING"] = True
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["auth"] = True
    r = c.post("/settings/email", data={"email_smtp_port": "²²"}, follow_redirects=False)
    assert r.status_code == 302                          # flashed + redirected, not 500
    assert appconfig.get(s.db_path, "email_smtp_port") in (None, "")   # bad value NOT stored


def test_classify_detects_content_shift_across_field_boundary(settings):
    db.upsert_task(settings.db_path, Task(name="t", prompt="p", schedule="0 * * * *"))
    t = db.get_task(settings.db_path, "t")
    f = lambda title, body: Finding(task_id=t.id, run_id="r", key="k", title=title, body=body, url="x")
    assert dedupe.classify(settings.db_path, f("Price 5", "")).value == "new"
    # same normalized concatenation, different field boundaries -> a REAL change
    assert dedupe.classify(settings.db_path, f("Price", "5")).value == "changed"


def test_classify_ignores_trivial_reformatting(settings):
    db.upsert_task(settings.db_path, Task(name="w", prompt="p", schedule="0 * * * *"))
    t = db.get_task(settings.db_path, "w")
    f = lambda title: Finding(task_id=t.id, run_id="r", key="k", title=title, body="b", url="u")
    assert dedupe.classify(settings.db_path, f("Hello World")).value == "new"
    # extra whitespace within a field is not a change
    assert dedupe.classify(settings.db_path, f("  Hello   World  ")).value == "same"

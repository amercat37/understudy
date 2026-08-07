"""Branch coverage for the dashboard routes — the validation / not-found / edge paths
that the happy-path suite in test_web.py doesn't exercise. CSRF is off in the test
settings fixture, so POSTs need no token."""
from __future__ import annotations

import io

import pytest

from understudy import appconfig, db
from understudy.web import create_app


@pytest.fixture
def app(settings, synced_task):
    application = create_app(settings)
    application.config["TESTING"] = True

    # Never actually run the agent from a route: swap the background executor for one
    # that records the submission and does nothing.
    class _FakeExecutor:
        def __init__(self):
            self.calls = []

        def submit(self, fn, *a, **k):
            self.calls.append((fn, a, k))
    application.config["RUN_EXECUTOR"] = _FakeExecutor()
    return application


@pytest.fixture
def client(app, settings):
    appconfig.set_password(settings.db_path, "supersecret")
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["auth"] = True
    return c


# --- unknown-task / not-found → 404 across every <name> route ---------------------

UNKNOWN_TASK_POSTS = [
    "/task/ghost/edit", "/task/ghost/delete", "/task/ghost/credentials",
    "/task/ghost/proposal/1/accept", "/task/ghost/proposal/1/decline",
    "/task/ghost/action/1/approve", "/task/ghost/action/1/decline",
    "/task/ghost/actions/approve_all", "/task/ghost/actions/run",
    "/task/ghost/toggle", "/task/ghost/run", "/task/ghost/assets",
    "/task/ghost/chat", "/task/ghost/chat/clear", "/task/ghost/mcp",
]


@pytest.mark.parametrize("path", UNKNOWN_TASK_POSTS)
def test_unknown_task_routes_404(client, path):
    assert client.post(path).status_code == 404


def test_unknown_getters_404(client):
    assert client.get("/task/ghost").status_code == 404
    assert client.get("/deliverable/999999").status_code == 404
    assert client.get("/assets/ghost/download").status_code == 404


# --- setup / login edge branches --------------------------------------------------

def test_setup_get_renders_when_no_password(app):
    assert app.test_client().get("/setup").status_code == 200


def test_setup_redirects_to_login_when_password_set(client):
    # password already set (client fixture set it) → GET /setup bounces to /login
    r = client.get("/setup", follow_redirects=False)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_setup_rejects_short_password(app, settings):
    r = app.test_client().post("/setup", data={"password": "short", "confirm": "short"})
    assert r.status_code == 200 and not appconfig.password_is_set(settings.db_path)


def test_setup_rejects_mismatched_confirm(app, settings):
    r = app.test_client().post("/setup", data={"password": "longenough1", "confirm": "different1"})
    assert r.status_code == 200 and not appconfig.password_is_set(settings.db_path)


def test_login_redirects_to_setup_when_no_password(app):
    # fresh app, no password → GET /login bounces to /setup
    r = app.test_client().get("/login", follow_redirects=False)
    assert r.status_code == 302 and "/setup" in r.headers["Location"]


# --- task edit: form error + save_run ---------------------------------------------

def test_edit_task_form_error_rerenders(client, synced_task):
    # empty name → _task_from_form returns an error → 200 re-render, not a redirect
    r = client.post(f"/task/{synced_task.name}/edit", data={"name": "", "prompt": "p"})
    assert r.status_code == 200


def test_edit_task_save_run_kicks_a_run(client, app, synced_task):
    r = client.post(f"/task/{synced_task.name}/edit",
                    data={"name": synced_task.name, "prompt": "do the thing",
                          "schedule": "0 * * * *", "mode": "read", "action": "save_run"})
    assert r.status_code == 302
    assert app.config["RUN_EXECUTOR"].calls  # a run was submitted


# --- suggest (form path) ----------------------------------------------------------

def test_suggest_prompt_form_path(client, monkeypatch):
    class _R:
        ok, suggestion, warnings, notes, error = True, "better prompt", [], [], ""
    monkeypatch.setattr("understudy.prompt_suggest.suggest",
                        lambda s, draft, write_mode=False: _R())
    r = client.post("/task/suggest", data={"prompt": "watch x", "mode": "read"})
    assert r.status_code == 200 and r.get_json()["suggestion"] == "better prompt"


# --- proposals / actions: not-pending + invalid decision --------------------------

def test_accept_missing_proposal_warns(client, synced_task):
    r = client.post(f"/task/{synced_task.name}/proposal/999/accept", follow_redirects=False)
    assert r.status_code == 302  # apply_proposal→None → warn flash, still redirects


def test_approve_missing_action_warns(client, synced_task):
    r = client.post(f"/task/{synced_task.name}/action/999/approve", follow_redirects=False)
    assert r.status_code == 302


def test_decide_all_invalid_decision_404(client, synced_task):
    assert client.post(f"/task/{synced_task.name}/actions/bogus_all").status_code == 404


def test_decide_all_approve_with_none_pending(client, synced_task):
    r = client.post(f"/task/{synced_task.name}/actions/approve_all", follow_redirects=False)
    assert r.status_code == 302


def test_run_approved_with_none_approved_warns(client, synced_task):
    r = client.post(f"/task/{synced_task.name}/actions/run", follow_redirects=False)
    assert r.status_code == 302


def test_run_now_submits(client, app, synced_task):
    r = client.post(f"/task/{synced_task.name}/run", follow_redirects=False)
    assert r.status_code == 302 and app.config["RUN_EXECUTOR"].calls


# --- settings validation branches -------------------------------------------------

def test_self_edits_bad_int_flashes_error(client):
    r = client.post("/settings/self-edits", data={"max_rewrites": "not-a-number"},
                    follow_redirects=False)
    assert r.status_code == 302  # error flash, redirect back to anchor


def test_storage_bad_int_flashes_error(client):
    r = client.post("/settings/storage", data={"deliverable_retention": "lots"})
    assert r.status_code == 302


def test_safety_invalid_mode(client, settings):
    client.post("/settings/safety", data={"safety_mode": "bananas"})
    # invalid mode is refused → global stays read_only
    assert appconfig.get(settings.db_path, "safety_mode") in (None, "read_only")


def test_email_bad_port_flashes_error(client, settings):
    client.post("/settings/email", data={"email_enabled": "on", "email_smtp_port": "abc",
                                          "email_to": "me@x.com"})
    # bad port bails before saving email_to
    assert appconfig.get(settings.db_path, "email_to") is None


def test_email_allowlist_saves(client, settings):
    client.post("/settings/email-allowlist", data={"email_send_allowlist": "a@x.com, b@y.com"})
    assert "a@x.com" in appconfig.email_send_allowlist(settings.db_path)


def test_slack_channel_saves(client, settings):
    client.post("/settings/slack", data={"slack_enabled": "on", "slack_channel": "C999NEW"})
    assert appconfig.get(settings.db_path, "slack_channel") == "C999NEW"


def test_system_secret_unknown_and_empty(client):
    assert client.post("/settings/secret", data={"name": "nope", "value": "x"}).status_code == 302
    assert client.post("/settings/secret",
                       data={"name": "claude_token", "value": ""}).status_code == 302


def test_system_secret_saved_then_deleted(client, settings):
    from understudy.vault import Vault
    client.post("/settings/secret", data={"name": "claude_token", "value": "sk-ant-xyz"})
    assert Vault(settings).exists("claude_token")
    client.post("/settings/secret/claude_token/delete")
    assert not Vault(settings).exists("claude_token")


# --- user secrets -----------------------------------------------------------------

def test_new_secret_invalid_name(client):
    r = client.post("/secrets/new", data={"name": "bad name!", "kind": "api_key", "value": "x"})
    assert r.status_code == 302  # invalid name → error flash


def test_new_secret_missing_fields(client):
    # site_login with no username/password → value is None → error flash
    r = client.post("/secrets/new", data={"name": "mylogin", "kind": "site_login"})
    assert r.status_code == 302


def test_new_secret_saved_and_deleted(client, settings):
    from understudy.vault import Vault
    client.post("/secrets/new", data={"name": "apikey1", "kind": "api_key", "value": "s3cret"})
    assert Vault(settings).exists("apikey1")
    client.post("/secrets/apikey1/delete")
    assert not Vault(settings).exists("apikey1")


# --- assets -----------------------------------------------------------------------

def test_save_asset_invalid_name(client):
    assert client.post("/assets/save", data={"name": "", "content": "x"}).status_code == 302


def test_save_and_delete_asset(client, settings):
    client.post("/assets/save", data={"name": "notes", "content": "hello"})
    assert db.get_asset(settings.db_path, "notes") is not None
    client.post("/assets/notes/delete")
    assert db.get_asset(settings.db_path, "notes") is None


def test_upload_text_asset(client, settings):
    data = {"files": (io.BytesIO(b"# reference\nsome text"), "ref.md")}
    r = client.post("/assets/upload", data=data, content_type="multipart/form-data")
    assert r.status_code == 302
    # the asset name is derived from the filename (basename kept, incl. extension)
    assert db.get_asset(settings.db_path, "ref.md") is not None


def test_upload_no_files(client):
    r = client.post("/assets/upload", data={}, content_type="multipart/form-data")
    assert r.status_code == 302  # "No files received" branch


def test_download_text_asset(client, settings):
    client.post("/assets/save", data={"name": "readme", "content": "plain text body"})
    r = client.get("/assets/readme/download")
    assert r.status_code == 200 and b"plain text body" in r.data
    assert "attachment" in r.headers["Content-Disposition"]


# --- chat -------------------------------------------------------------------------

def test_chat_empty_message_is_noop(client, synced_task):
    # empty message → no chat.send call, just a redirect
    r = client.post(f"/task/{synced_task.name}/chat", data={"message": "  "},
                    follow_redirects=False)
    assert r.status_code == 302


def test_chat_sends_message(client, synced_task, monkeypatch):
    seen = {}
    monkeypatch.setattr("understudy.chat.send",
                        lambda s, t, m: seen.update(msg=m))
    client.post(f"/task/{synced_task.name}/chat", data={"message": "how's it going"})
    assert seen.get("msg") == "how's it going"


def test_chat_clear(client, synced_task):
    assert client.post(f"/task/{synced_task.name}/chat/clear",
                       follow_redirects=False).status_code == 302


# --- MCP servers ------------------------------------------------------------------

def test_mcp_save_invalid(client):
    assert client.post("/mcp/save", data={"name": "", "url": ""}).status_code == 302


def test_mcp_save_normalizes_mode_and_auth(client, settings):
    client.post("/mcp/save", data={"name": "srv1", "url": "https://mcp.example/x",
                                   "mode": "bogus", "auth_kind": "bogus", "enabled": "on"})
    srv = db.get_mcp_server(settings.db_path, "srv1")
    assert srv is not None and srv.mode == "write" and srv.auth_kind == "none"


def test_mcp_delete(client, settings):
    client.post("/mcp/save", data={"name": "srv2", "url": "https://mcp.example/y"})
    client.post("/mcp/srv2/delete")
    assert db.get_mcp_server(settings.db_path, "srv2") is None


def test_mcp_test_no_server(client):
    r = client.post("/mcp/ghost/test")
    assert r.status_code == 200 and r.get_json()["ok"] is False


def test_mcp_test_with_server(client, settings, monkeypatch):
    client.post("/mcp/save", data={"name": "srv3", "url": "https://mcp.example/z"})
    monkeypatch.setattr("understudy.mcp_runtime.discover_tools",
                        lambda s, server: (True, ["tool_a"], "ok"))
    r = client.post("/mcp/srv3/test")
    assert r.get_json() == {"ok": True, "message": "ok", "tools": ["tool_a"]}


# --- sessions (invalid-input branches; no browser spawned) ------------------------

def test_authenticate_invalid_url(client):
    r = client.post("/sessions/authenticate", data={"url": "ftp://nope"}, follow_redirects=False)
    assert r.status_code == 302  # non-http(s) refused


def test_verify_invalid_domain(client):
    r = client.post("/sessions/logins/.../verify")
    assert r.status_code == 200 and r.get_json()["ok"] is False


def test_relogin_invalid_domain(client):
    assert client.post("/sessions/logins/.../relogin", follow_redirects=False).status_code == 302


def test_forget_invalid_domain(client):
    assert client.post("/sessions/logins/.../forget", follow_redirects=False).status_code == 302


def test_hide_and_unhide_login(client, settings):
    client.post("/sessions/logins/ebay.com/hide")
    assert "ebay.com" in appconfig.hidden_logins(settings.db_path)
    client.post("/sessions/logins/ebay.com/unhide")
    assert "ebay.com" not in appconfig.hidden_logins(settings.db_path)


def test_logins_status_json(client):
    r = client.get("/sessions/logins/status")
    assert r.status_code == 200 and "logins" in r.get_json()


# --- unserved-write-cap warning on the task form ----------------------------------

def test_write_cap_needing_mcp_warns_without_one(client):
    r = client.post("/task/new", data={"name": "w-slack", "prompt": "post a thing",
                    "schedule": "0 * * * *", "mode": "write", "capabilities": ["slack_write"]},
                    follow_redirects=True)
    assert b"need a bound MCP write server" in r.data


def test_web_write_alone_does_not_warn(client):
    # web_write has built-in browser verbs → no MCP needed, no warning
    r = client.post("/task/new", data={"name": "w-buy", "prompt": "click buy",
                    "schedule": "0 * * * *", "mode": "write", "capabilities": ["web_write"]},
                    follow_redirects=True)
    assert b"need a bound MCP write server" not in r.data


# --- interactive OAuth connect / callback for public MCP servers ------------------

def _save_oauth_server(settings, name="gcal", with_secret=True):
    from understudy.models import McpServer
    from understudy.vault import Vault
    db.upsert_mcp_server(settings.db_path, McpServer(
        name=name, url=f"https://{name}/mcp/v1", mode="read", auth_kind="oauth2",
        auth={"authorize_endpoint": "https://prov/authorize", "token_endpoint": "https://prov/token",
              "client_id": "CID", "scope": "calendar.events",
              "authorize_params": "access_type=offline&prompt=consent"}))
    if with_secret:
        Vault(settings).set(f"mcp:{name}", "mcp", {"secret": "CSECRET"})


def test_connect_redirects_to_provider_with_pkce_and_state(client, settings):
    _save_oauth_server(settings)
    r = client.get("/mcp/gcal/connect", follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["Location"]
    assert loc.startswith("https://prov/authorize?")
    for frag in ("client_id=CID", "code_challenge=", "code_challenge_method=S256",
                 "response_type=code", "state=", "access_type=offline", "prompt=consent"):
        assert frag in loc
    # the CSRF state + PKCE verifier were stashed in the session for the callback
    with client.session_transaction() as sess:
        assert sess["mcp_oauth"]["server"] == "gcal" and sess["mcp_oauth"]["verifier"]


def test_connect_refuses_without_client_secret(client, settings):
    _save_oauth_server(settings, with_secret=False)
    r = client.get("/mcp/gcal/connect", follow_redirects=True)
    assert b"client secret" in r.data


def test_connect_refuses_non_oauth_server(client, settings):
    from understudy.models import McpServer
    db.upsert_mcp_server(settings.db_path, McpServer(name="m2msrv", url="https://x/mcp",
                         mode="read", auth_kind="m2m"))
    r = client.get("/mcp/m2msrv/connect", follow_redirects=True)
    assert b"not configured for OAuth" in r.data


def test_callback_stores_refresh_token_on_success(client, settings, monkeypatch):
    from understudy.vault import Vault
    _save_oauth_server(settings)
    monkeypatch.setattr("understudy.mcp_runtime.exchange_code_for_tokens",
                        lambda *a, **k: ("RT-CAPTURED", "connected"))
    with client.session_transaction() as sess:
        sess["mcp_oauth"] = {"server": "gcal", "state": "S1", "verifier": "V1"}
    r = client.get("/oauth/callback?code=AUTH&state=S1", follow_redirects=True)
    assert b"Connected" in r.data
    v = Vault(settings).get("mcp:gcal")
    assert v["refresh_token"] == "RT-CAPTURED" and v["secret"] == "CSECRET"  # secret preserved


def test_callback_rejects_state_mismatch(client, settings, monkeypatch):
    from understudy.vault import Vault
    _save_oauth_server(settings)
    called = {"n": 0}
    monkeypatch.setattr("understudy.mcp_runtime.exchange_code_for_tokens",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1) or ("X", "y"))
    with client.session_transaction() as sess:
        sess["mcp_oauth"] = {"server": "gcal", "state": "GOOD", "verifier": "V1"}
    r = client.get("/oauth/callback?code=AUTH&state=EVIL", follow_redirects=True)
    assert b"state check failed" in r.data
    assert called["n"] == 0                       # never exchanged on a bad state
    assert "refresh_token" not in (Vault(settings).get("mcp:gcal") or {})


def test_callback_handles_provider_error(client, settings):
    _save_oauth_server(settings)
    with client.session_transaction() as sess:
        sess["mcp_oauth"] = {"server": "gcal", "state": "S", "verifier": "V"}
    r = client.get("/oauth/callback?error=access_denied", follow_redirects=True)
    assert b"declined or failed" in r.data


def _save_dcr_server(settings, name="jira"):
    from understudy.models import McpServer
    db.upsert_mcp_server(settings.db_path, McpServer(
        name=name, url=f"https://mcp.{name}.com/v1", mode="read", auth_kind="oauth_dcr", auth={}))


def test_dcr_connect_discovers_registers_and_redirects(client, settings, monkeypatch):
    from understudy.vault import Vault
    _save_dcr_server(settings)
    monkeypatch.setattr("understudy.mcp_runtime.discover_oauth", lambda url, **k: (
        {"authorization_endpoint": "https://as/authorize", "token_endpoint": "https://as/token",
         "registration_endpoint": "https://as/register", "scopes_supported": ["read:x"]}, "discovered"))
    monkeypatch.setattr("understudy.mcp_runtime.register_client",
                        lambda *a, **k: ("DYN-CID", "DYN-SEC", "registered"))
    r = client.get("/mcp/jira/connect", follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["Location"]
    assert loc.startswith("https://as/authorize?") and "client_id=DYN-CID" in loc
    assert "offline_access" in loc          # ensured so unattended runs get a refresh token
    # discovered endpoints + registered client persisted on the server + secret in the vault
    srv = db.get_mcp_server(settings.db_path, "jira")
    assert srv.auth["authorize_endpoint"] == "https://as/authorize"
    assert srv.auth["client_id"] == "DYN-CID"
    assert Vault(settings).get("mcp:jira")["secret"] == "DYN-SEC"


def test_dcr_connect_discovery_failure(client, settings, monkeypatch):
    _save_dcr_server(settings, "notion")
    monkeypatch.setattr("understudy.mcp_runtime.discover_oauth", lambda url, **k: (None, "no metadata"))
    r = client.get("/mcp/notion/connect", follow_redirects=True)
    assert b"Auto-discovery failed" in r.data


def test_dcr_connect_registration_failure(client, settings, monkeypatch):
    _save_dcr_server(settings, "linear")
    monkeypatch.setattr("understudy.mcp_runtime.discover_oauth", lambda url, **k: (
        {"authorization_endpoint": "https://as/a", "token_endpoint": "https://as/t",
         "registration_endpoint": "", "scopes_supported": []}, "discovered"))
    monkeypatch.setattr("understudy.mcp_runtime.register_client",
                        lambda *a, **k: (None, None, "does not support dynamic registration"))
    r = client.get("/mcp/linear/connect", follow_redirects=True)
    assert b"Dynamic registration failed" in r.data


def test_save_mcp_oauth2_stores_config_and_merges_secret(client, settings):
    """Saving an oauth2 server keeps its config; re-saving must NOT wipe a refresh token
    already captured by Connect (the merge fix)."""
    from understudy.vault import Vault
    Vault(settings).set("mcp:g", "mcp", {"secret": "old", "refresh_token": "RT-keep"})
    client.post("/mcp/save", data={"name": "g", "url": "https://g/mcp/v1", "mode": "read",
        "auth_kind": "oauth2", "authorize_endpoint": "https://prov/auth",
        "token_endpoint": "https://prov/tok", "client_id": "CID", "scope": "cal",
        "authorize_params": "access_type=offline", "secret": "newsecret"})
    srv = db.get_mcp_server(settings.db_path, "g")
    assert srv.auth_kind == "oauth2"
    assert srv.auth["authorize_endpoint"] == "https://prov/auth"
    assert srv.auth["authorize_params"] == "access_type=offline"
    v = Vault(settings).get("mcp:g")
    assert v["secret"] == "newsecret" and v["refresh_token"] == "RT-keep"


def test_connect_oauth2_adds_offline_access_for_oidc_provider(client, settings):
    """OIDC oauth2 (Authentik, …): Understudy always requests offline_access so it gets a
    refresh token — otherwise the exchange fails with 'no refresh_token returned'."""
    import urllib.parse
    from understudy.models import McpServer
    from understudy.vault import Vault
    db.upsert_mcp_server(settings.db_path, McpServer(
        name="authentiksrv", url="https://a/mcp/v1", mode="read", auth_kind="oauth2",
        auth={"authorize_endpoint": "https://prov/authorize", "token_endpoint": "https://prov/token",
              "client_id": "CID", "scope": "openid"}))  # OIDC, no access_type=offline
    Vault(settings).set("mcp:authentiksrv", "mcp", {"secret": "CSECRET"})
    r = client.get("/mcp/authentiksrv/connect", follow_redirects=False)
    assert r.status_code == 302
    q = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["Location"]).query)
    assert "offline_access" in q["scope"][0].split()
    srv = db.get_mcp_server(settings.db_path, "authentiksrv")
    assert "offline_access" in (srv.auth.get("scope") or "").split()


def test_connect_oauth2_skips_offline_access_for_google_style(client, settings):
    """Google-style (access_type=offline in authorize_params) gets its refresh token that
    way and REJECTS offline_access as a scope — so we must NOT add it."""
    import urllib.parse
    _save_oauth_server(settings)  # gcal: authorize_params="access_type=offline&prompt=consent"
    r = client.get("/mcp/gcal/connect", follow_redirects=False)
    loc = r.headers["Location"]
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    assert "offline_access" not in q["scope"][0].split()
    assert "access_type=offline" in loc   # Google's real refresh mechanism is intact


def test_connect_oauth2_does_not_duplicate_offline_access(client, settings):
    import urllib.parse
    from understudy.models import McpServer
    from understudy.vault import Vault
    db.upsert_mcp_server(settings.db_path, McpServer(
        name="gc2", url="https://gc2/mcp/v1", mode="read", auth_kind="oauth2",
        auth={"authorize_endpoint": "https://prov/authorize", "token_endpoint": "https://prov/token",
              "client_id": "CID", "scope": "calendar.events offline_access"}))
    Vault(settings).set("mcp:gc2", "mcp", {"secret": "CSECRET"})
    r = client.get("/mcp/gc2/connect", follow_redirects=False)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["Location"]).query)
    assert q["scope"][0].split().count("offline_access") == 1


def test_save_mcp_stores_registration_token_in_vault(client, settings):
    from understudy.vault import Vault
    client.post("/mcp/save", data={"name": "dcrsrv", "url": "https://mcp.x/v1",
                                   "auth_kind": "oauth_dcr", "mode": "read",
                                   "registration_token": "PROJ-TOKEN-9"})
    assert Vault(settings).get("mcp:dcrsrv")["registration_token"] == "PROJ-TOKEN-9"


def test_dcr_connect_passes_registration_token_to_register(client, settings, monkeypatch):
    """Token-gated DCR: the stored initial access token must be handed to register_client."""
    from understudy.vault import Vault
    _save_dcr_server(settings, "gated")
    Vault(settings).set("mcp:gated", "mcp", {"registration_token": "ITOK-XYZ"})
    monkeypatch.setattr("understudy.mcp_runtime.discover_oauth", lambda url, **k: (
        {"authorization_endpoint": "https://as/a", "token_endpoint": "https://as/t",
         "registration_endpoint": "https://as/register", "scopes_supported": ["read:x"]}, "discovered"))
    captured = {}
    def fake_register(reg_ep, redirect, name, scope, initial_access_token="", **k):
        captured["token"] = initial_access_token
        return ("CID", "SEC", "registered")
    monkeypatch.setattr("understudy.mcp_runtime.register_client", fake_register)
    r = client.get("/mcp/gated/connect", follow_redirects=False)
    assert r.status_code == 302
    assert captured["token"] == "ITOK-XYZ"


def test_connect_oauth2_empty_scope_becomes_offline_access(client, settings):
    import urllib.parse
    from understudy.models import McpServer
    from understudy.vault import Vault
    db.upsert_mcp_server(settings.db_path, McpServer(
        name="emptyscope", url="https://x/mcp", mode="read", auth_kind="oauth2",
        auth={"authorize_endpoint": "https://p/a", "token_endpoint": "https://p/t", "client_id": "CID", "scope": ""}))
    Vault(settings).set("mcp:emptyscope", "mcp", {"secret": "S"})
    r = client.get("/mcp/emptyscope/connect")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["Location"]).query)
    assert q["scope"][0].split() == ["offline_access"]


def test_mcp_page_renders_row_layout_and_registration_field(client, settings):
    from understudy.models import McpServer
    db.upsert_mcp_server(settings.db_path, McpServer(name="rendersrv", url="https://r/mcp",
                         mode="write", auth_kind="oauth_dcr"))
    html = client.get("/mcp").get_data(as_text=True)
    assert 'class="actions"' in html and 'class="mono muted url"' in html  # line-2 buttons + truncation
    assert 'name="registration_token"' in html                              # DCR field
    assert ">Test<" in html and ">Delete<" in html

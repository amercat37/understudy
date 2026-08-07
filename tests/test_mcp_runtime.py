"""Tests for MCP runtime: token minting, auth headers, read/write gating, config."""
from __future__ import annotations

import dataclasses
import json

from understudy import appconfig, db, mcp_runtime
from understudy.models import McpServer, Task, TaskMode
from understudy.vault import Vault


def _m2m(name="memory-vault", mode="read"):
    return McpServer(name=name, url=f"https://{name}/mcp", mode=mode, auth_kind="m2m",
                     auth={"token_endpoint": "https://auth/token/", "client_id": "cid",
                           "username": "svc", "scope": "openid"})


def _ok_post(token="TESTTOKEN"):
    def post(url, form):
        return 200, {"access_token": token, "token_type": "bearer"}
    return post


def _oauth2(name="gcal", mode="read"):
    return McpServer(name=name, url=f"https://{name}/mcp/v1", mode=mode, auth_kind="oauth2",
                     auth={"authorize_endpoint": "https://prov/authorize",
                           "token_endpoint": "https://prov/token", "client_id": "cid",
                           "scope": "calendar.events"})


# --- oauth2: refresh, code-exchange, auth header ------------------------
def test_refresh_access_token_uses_refresh_grant(settings):
    seen = {}
    def post(url, form):
        seen.update(form); return 200, {"access_token": "AT-123"}
    tok = mcp_runtime.refresh_access_token(_oauth2(), "RT-abc", "csecret", post_fn=post)
    assert tok == "AT-123"
    assert seen["grant_type"] == "refresh_token" and seen["refresh_token"] == "RT-abc"
    assert seen["client_id"] == "cid" and seen["client_secret"] == "csecret"


def test_refresh_access_token_none_on_failure(settings):
    assert mcp_runtime.refresh_access_token(_oauth2(), "RT", "cs",
        post_fn=lambda u, f: (400, {"error": "invalid_grant"})) is None
    # no refresh token -> None without calling the endpoint
    assert mcp_runtime.refresh_access_token(_oauth2(), "", "cs", post_fn=_ok_post()) is None


def test_exchange_code_captures_refresh_token(settings):
    seen = {}
    def post(url, form):
        seen.update(form); return 200, {"access_token": "AT", "refresh_token": "RT-new"}
    rt, msg = mcp_runtime.exchange_code_for_tokens(_oauth2(), "AUTHCODE", "verifier123",
                                                   "http://127.0.0.1:8765/oauth/callback", "cs",
                                                   post_fn=post)
    assert rt == "RT-new" and msg == "connected"
    assert seen["grant_type"] == "authorization_code" and seen["code"] == "AUTHCODE"
    assert seen["code_verifier"] == "verifier123"
    assert seen["redirect_uri"] == "http://127.0.0.1:8765/oauth/callback"


def test_exchange_code_reports_missing_refresh_token(settings):
    rt, msg = mcp_runtime.exchange_code_for_tokens(_oauth2(), "c", "v", "uri", "cs",
        post_fn=lambda u, f: (200, {"access_token": "AT"}))  # no refresh_token
    assert rt is None and "offline" in msg


def test_authorization_header_oauth2_refreshes_from_vault(settings):
    Vault(settings).set("mcp:gcal", "mcp", {"secret": "csecret", "refresh_token": "RT-stored"})
    seen = {}
    def post(url, form):
        seen.update(form); return 200, {"access_token": "AT-live"}
    hdr = mcp_runtime.authorization_header(settings, _oauth2(), post_fn=post)
    assert hdr == "Bearer AT-live"
    assert seen["grant_type"] == "refresh_token" and seen["refresh_token"] == "RT-stored"


def test_authorization_header_oauth2_none_when_not_connected(settings):
    # registered but never connected (no refresh token) -> no header, endpoint never hit
    Vault(settings).set("mcp:gcal", "mcp", {"secret": "csecret"})
    called = {"n": 0}
    def post(url, form):
        called["n"] += 1; return 200, {"access_token": "x"}
    assert mcp_runtime.authorization_header(settings, _oauth2(), post_fn=post) is None
    assert called["n"] == 0


def test_oauth_redirect_uri_from_config(settings):
    assert settings.oauth_redirect_uri() == f"http://{settings.web_host}:{settings.web_port}/oauth/callback"
    s = dataclasses.replace(settings, oauth_redirect_base="http://127.0.0.1:9000/")
    assert s.oauth_redirect_uri() == "http://127.0.0.1:9000/oauth/callback"


# --- DCR: metadata discovery + dynamic registration + token rotation ----
def _discovery_get(url):
    if "oauth-protected-resource" in url:
        return 200, {"authorization_servers": ["https://as.example"], "scopes_supported": ["read:x"]}
    if "oauth-authorization-server" in url:
        return 200, {"authorization_endpoint": "https://as.example/authorize",
                     "token_endpoint": "https://as.example/token",
                     "registration_endpoint": "https://as.example/register",
                     "scopes_supported": ["read:x", "offline_access"]}
    return 404, {}


def test_discover_oauth_finds_endpoints():
    meta, msg = mcp_runtime.discover_oauth("https://mcp.prov.com/v1", get_json=_discovery_get)
    assert msg == "discovered"
    assert meta["authorization_endpoint"] == "https://as.example/authorize"
    assert meta["token_endpoint"] == "https://as.example/token"
    assert meta["registration_endpoint"] == "https://as.example/register"
    assert "offline_access" in meta["scopes_supported"]


def test_discover_oauth_reports_missing_metadata():
    meta, msg = mcp_runtime.discover_oauth("https://mcp.prov.com/v1", get_json=lambda u: (404, {}),
                                           probe=lambda u: None)  # no WWW-Authenticate hint either
    assert meta is None and "could not find" in msg


def test_discover_oauth_path_aware_wellknown(monkeypatch):
    """Regression: Atlassian serves metadata at the RFC-9728 PATH-AWARE location
    ({origin}/.well-known/oauth-protected-resource{path}); the origin/appended forms 404."""
    def get(url):
        if url == "https://mcp.atlassian.com/.well-known/oauth-protected-resource/v1/mcp/authv2":
            return 200, {"authorization_servers": ["https://auth.x/tenant"],
                         "scopes_supported": ["read:jira-work", "offline_access"]}
        if url == "https://auth.x/.well-known/oauth-authorization-server/tenant":
            return 200, {"authorization_endpoint": "https://auth.x/authorize",
                         "token_endpoint": "https://auth.x/oauth/token",
                         "registration_endpoint": "https://auth.x/tenant/dcr/register"}
        return 404, {}
    meta, msg = mcp_runtime.discover_oauth("https://mcp.atlassian.com/v1/mcp/authv2",
                                           get_json=get, probe=lambda u: None)
    assert msg == "discovered"
    assert meta["registration_endpoint"] == "https://auth.x/tenant/dcr/register"
    assert "read:jira-work" in meta["scopes_supported"]


def test_discover_oauth_uses_www_authenticate_probe():
    """When the guessed well-known 404s, fall back to the 401 WWW-Authenticate resource_metadata."""
    hinted = "https://mcp.x/.well-known/oauth-protected-resource/deep/path"
    def get(url):
        if url == hinted:
            return 200, {"authorization_servers": ["https://as.x"]}
        if "oauth-authorization-server" in url:
            return 200, {"authorization_endpoint": "https://as.x/a", "token_endpoint": "https://as.x/t"}
        return 404, {}
    meta, msg = mcp_runtime.discover_oauth("https://mcp.x/weird", get_json=get, probe=lambda u: hinted)
    assert msg == "discovered" and meta["authorization_endpoint"] == "https://as.x/a"


def test_register_client_dynamic():
    seen = {}
    def post_json(url, obj, headers=None):
        seen.update(url=url, obj=obj, headers=headers)
        return 201, {"client_id": "DYN-CID", "client_secret": "DYN-SECRET"}
    cid, secret, msg = mcp_runtime.register_client("https://as.example/register",
        "http://127.0.0.1:8765/oauth/callback", "Understudy", "read:x offline_access",
        post_json=post_json)
    assert cid == "DYN-CID" and secret == "DYN-SECRET" and msg == "registered"
    assert seen["obj"]["redirect_uris"] == ["http://127.0.0.1:8765/oauth/callback"]
    assert "authorization_code" in seen["obj"]["grant_types"]
    assert seen["headers"] is None   # open registration: no auth header sent


def test_register_client_sends_initial_access_token():
    """Token-gated DCR endpoints (RFC 7591 §3) require a Bearer initial access token."""
    seen = {}
    def post_json(url, obj, headers=None):
        seen["headers"] = headers
        return 201, {"client_id": "CID"}
    cid, _s, msg = mcp_runtime.register_client("https://as/register", "uri", "U", "scope",
        initial_access_token="ITOK-123", post_json=post_json)
    assert cid == "CID" and msg == "registered"
    assert seen["headers"] == {"Authorization": "Bearer ITOK-123"}


def test_register_client_no_endpoint():
    cid, secret, msg = mcp_runtime.register_client("", "uri", "n", "s")
    assert cid is None and "does not support dynamic registration" in msg


def test_refresh_persists_rotated_token(settings):
    """A provider that ROTATES the refresh token: authorization_header must store the new one,
    or the next run's refresh would use a now-invalid token."""
    from understudy.models import McpServer
    srv = McpServer(name="dcr", url="https://mcp/v1", mode="read", auth_kind="oauth_dcr",
                    auth={"token_endpoint": "https://as/token", "client_id": "cid"})
    Vault(settings).set("mcp:dcr", "mcp", {"secret": "cs", "refresh_token": "RT-old"})
    def rotating_post(url, form):
        return 200, {"access_token": "AT", "refresh_token": "RT-NEW"}  # rotated
    hdr = mcp_runtime.authorization_header(settings, srv, post_fn=rotating_post)
    assert hdr == "Bearer AT"
    assert Vault(settings).get("mcp:dcr")["refresh_token"] == "RT-NEW"  # persisted


def test_no_rotation_keeps_same_token(settings):
    from understudy.models import McpServer
    srv = McpServer(name="g", url="https://mcp/v1", mode="read", auth_kind="oauth2",
                    auth={"token_endpoint": "https://as/token", "client_id": "cid"})
    Vault(settings).set("mcp:g", "mcp", {"secret": "cs", "refresh_token": "RT-keep"})
    hdr = mcp_runtime.authorization_header(settings, srv,
        post_fn=lambda u, f: (200, {"access_token": "AT"}))  # no refresh_token in response
    assert hdr == "Bearer AT"
    assert Vault(settings).get("mcp:g")["refresh_token"] == "RT-keep"  # unchanged


# --- token minting ------------------------------------------------------
def test_mint_token_m2m_username_form(settings):
    seen = {}

    def post(url, form):
        seen.update(form)
        return 200, {"access_token": "T"}

    tok = mcp_runtime.mint_token(_m2m(), "app-pw", post_fn=post)
    assert tok == "T"
    assert seen["grant_type"] == "client_credentials"
    assert seen["username"] == "svc" and seen["password"] == "app-pw"
    assert "client_secret" not in seen


def test_mint_token_client_secret_form(settings):
    s = _m2m()
    s.auth.pop("username")
    seen = {}

    def post(url, form):
        seen.update(form)
        return 200, {"access_token": "T"}

    mcp_runtime.mint_token(s, "the-secret", post_fn=post)
    assert seen["client_secret"] == "the-secret" and "username" not in seen


def test_mint_token_failure_returns_none(settings):
    def post(url, form):
        return 400, {"error": "invalid_grant"}
    assert mcp_runtime.mint_token(_m2m(), "x", post_fn=post) is None


def test_default_post_sends_real_user_agent(monkeypatch):
    """A WAF in front of the IdP rejects the default Python-urllib UA with 403 —
    the request must carry a real User-Agent."""
    captured = {}

    class FakeResp:
        status = 200
        def read(self): return b'{"access_token":"T"}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        captured["ua"] = req.get_header("User-agent")
        return FakeResp()

    monkeypatch.setattr(mcp_runtime.urllib.request, "urlopen", fake_urlopen)
    mcp_runtime._default_post("https://idp/token/", {"grant_type": "client_credentials"})
    assert captured["ua"] and "urllib" not in captured["ua"].lower()


# --- authorization header ----------------------------------------------
def test_auth_header_none(settings):
    s = McpServer(name="x", url="u", auth_kind="none")
    assert mcp_runtime.authorization_header(settings, s) is None


def test_auth_header_bearer(settings):
    db.upsert_mcp_server(settings.db_path, McpServer(name="b", url="u", auth_kind="bearer"))
    Vault(settings).set("mcp:b", "mcp", {"secret": "STATIC"})
    s = db.get_mcp_server(settings.db_path, "b")
    assert mcp_runtime.authorization_header(settings, s) == "Bearer STATIC"


def test_auth_header_m2m_mints(settings):
    Vault(settings).set("mcp:memory-vault", "mcp", {"secret": "app-pw"})
    hdr = mcp_runtime.authorization_header(settings, _m2m(), post_fn=_ok_post("MINTED"))
    assert hdr == "Bearer MINTED"


def test_auth_header_m2m_missing_secret_skips_without_calling_idp(settings):
    called = {"n": 0}

    def post(url, form):
        called["n"] += 1
        return 200, {"access_token": "SHOULD-NOT-HAPPEN"}

    # no vault secret set for this server -> skip early, never hit the IdP
    hdr = mcp_runtime.authorization_header(settings, _m2m(), post_fn=post)
    assert hdr is None and called["n"] == 0


# --- gating (the safety-critical part) ---------------------------------
def _task(mode=TaskMode.READ):
    return Task(name="t", prompt="p", schedule="0 * * * *", mode=mode, id=1)


def test_read_server_always_usable(settings):
    assert mcp_runtime.is_usable(settings, _m2m(mode="read"), _task(TaskMode.READ)) is True


def test_write_server_gated_in_read_only(settings):
    # global is read_only (default) -> write server never usable, even a write task
    assert mcp_runtime.is_usable(settings, _m2m(mode="write"), _task(TaskMode.READ)) is False
    assert mcp_runtime.is_usable(settings, _m2m(mode="write"), _task(TaskMode.WRITE)) is False


def test_write_server_usable_only_on_execute_pass(settings):
    appconfig.set_safety_mode(settings.db_path, "read_write")
    wsrv, wtask = _m2m(mode="write"), _task(TaskMode.WRITE)
    # both locks open but a PLAN pass (execute=False) still withholds the write server
    assert mcp_runtime.is_usable(settings, wsrv, wtask) is False
    assert mcp_runtime.is_usable(settings, wsrv, wtask, execute=False) is False
    # only an approved EXECUTE pass grants it
    assert mcp_runtime.is_usable(settings, wsrv, wtask, execute=True) is True
    # and a read task can't use a write server even on an execute pass
    assert mcp_runtime.is_usable(settings, wsrv, _task(TaskMode.READ), execute=True) is False
    # a READ server is always usable (no execute needed)
    assert mcp_runtime.is_usable(settings, _m2m(mode="read"), wtask) is True


def test_disabled_server_not_usable(settings):
    s = _m2m(mode="read")
    s.enabled = False
    assert mcp_runtime.is_usable(settings, s, _task()) is False


# --- prepare (config generation + grants) ------------------------------
def test_prepare_no_servers_returns_base(settings, synced_task):
    path, grants, is_temp = mcp_runtime.prepare(settings, synced_task)
    assert grants == [] and is_temp is False


def test_prepare_adds_compute_server_for_documents_capability(settings, synced_task):
    """A `documents` task gets the built-in compute MCP server + mcp__compute grant, even
    with no bound remote servers."""
    import dataclasses
    t = dataclasses.replace(synced_task, capabilities=["web", "documents"])
    db.upsert_task(settings.db_path, t)
    path, grants, is_temp = mcp_runtime.prepare(settings, db.get_task(settings.db_path, t.name))
    assert is_temp is True and "mcp__compute" in grants
    cfg = json.loads(path.read_text())
    entry = cfg["mcpServers"]["compute"]
    assert entry["args"] == ["-m", "understudy.compute_mcp"]
    assert "COMPUTE_URL" in entry["env"]
    path.unlink()


def test_prepare_no_compute_without_capability(settings, synced_task):
    path, grants, is_temp = mcp_runtime.prepare(settings, synced_task)
    assert "mcp__compute" not in grants  # ordinary task never gets the sandbox


def test_prepare_read_server_writes_config_and_grant(settings, synced_task):
    db.upsert_mcp_server(settings.db_path, _m2m(mode="read"))
    Vault(settings).set("mcp:memory-vault", "mcp", {"secret": "app-pw"})
    db.set_task_mcp_servers(settings.db_path, synced_task.id, ["memory-vault"])
    path, grants, is_temp = mcp_runtime.prepare(settings, synced_task, post_fn=_ok_post("TOK"))
    assert is_temp is True and grants == ["mcp__memory-vault"]
    cfg = json.loads(path.read_text())
    entry = cfg["mcpServers"]["memory-vault"]
    assert entry["url"] == "https://memory-vault/mcp"
    assert entry["headers"]["Authorization"] == "Bearer TOK"
    path.unlink()


def test_prepare_gated_write_server_omitted(settings, synced_task):
    # write server, read-only global -> not included at all (no config, no grant)
    db.upsert_mcp_server(settings.db_path, _m2m(mode="write"))
    Vault(settings).set("mcp:memory-vault", "mcp", {"secret": "x"})
    db.set_task_mcp_servers(settings.db_path, synced_task.id, ["memory-vault"])
    path, grants, is_temp = mcp_runtime.prepare(settings, synced_task, post_fn=_ok_post())
    assert grants == [] and is_temp is False   # gated out entirely


def test_prepare_skips_server_when_token_mint_fails(settings, synced_task):
    db.upsert_mcp_server(settings.db_path, _m2m(mode="read"))
    Vault(settings).set("mcp:memory-vault", "mcp", {"secret": "x"})
    db.set_task_mcp_servers(settings.db_path, synced_task.id, ["memory-vault"])

    def bad_post(url, form):
        return 401, {"error": "nope"}

    path, grants, is_temp = mcp_runtime.prepare(settings, synced_task, post_fn=bad_post)
    # server auth failed -> omitted from config; no grant
    if path:
        cfg = json.loads(path.read_text())
        assert "memory-vault" not in cfg.get("mcpServers", {})
        path.unlink()
    assert "mcp__memory-vault" not in grants


# --- discovery ----------------------------------------------------------
def test_discover_tools_parses_names(settings):
    db.upsert_mcp_server(settings.db_path, McpServer(name="mv", url="https://mv/mcp", auth_kind="none"))
    s = db.get_mcp_server(settings.db_path, "mv")

    class FakeResp:
        def __init__(self, body, headers=None):
            self._b = body; self.status = 200; self.headers = headers or {}
        def read(self): return self._b.encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    calls = []

    def opener(req, timeout=None):
        calls.append(json.loads(req.data))
        method = json.loads(req.data).get("method")
        if method == "initialize":
            return FakeResp('{"jsonrpc":"2.0","id":1,"result":{}}', {"mcp-session-id": "sid1"})
        if method == "tools/list":
            return FakeResp('data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_notes"},{"name":"get_note"}]}}')
        return FakeResp('{}')

    ok, tools, msg = mcp_runtime.discover_tools(settings, s, opener=opener)
    assert ok is True
    assert tools == ["search_notes", "get_note"]


# --- end-to-end through the runner -------------------------------------
def test_runner_wires_mcp_into_agent(settings, synced_task):
    """A bound read server → the agent gets --mcp-config (with the bearer header)
    and the mcp__<name> grant in --allowedTools; the temp config is cleaned up."""
    from understudy.runner import run_task
    db.upsert_mcp_server(settings.db_path, McpServer(name="memory-vault", url="https://mv/mcp",
                                                     mode="read", auth_kind="bearer"))
    Vault(settings).set("mcp:memory-vault", "mcp", {"secret": "TOK123"})
    db.set_task_mcp_servers(settings.db_path, synced_task.id, ["memory-vault"])
    cap = {}

    def cli(argv, env, timeout):
        cap["argv"] = argv
        mi = argv.index("--mcp-config")
        with open(argv[mi + 1]) as f:
            cap["cfg"] = json.load(f)
        cap["cfg_path"] = argv[mi + 1]
        return 0, json.dumps({"result": json.dumps({"status": "ok", "items": []})}), ""

    run_task(settings, synced_task, run_cli=cli, slack=None)
    argv = cap["argv"]
    ai = argv.index("--allowedTools")
    assert "mcp__memory-vault" in argv[ai + 1]                     # grant present
    assert cap["cfg"]["mcpServers"]["memory-vault"]["headers"]["Authorization"] == "Bearer TOK123"
    import os
    assert not os.path.exists(cap["cfg_path"])                     # temp config cleaned up


def test_runner_omits_gated_write_server(settings, synced_task):
    """A write server bound to a read-only task → no grant, base config only."""
    from understudy.runner import run_task
    db.upsert_mcp_server(settings.db_path, McpServer(name="mealie", url="https://m/mcp",
                                                     mode="write", auth_kind="bearer"))
    Vault(settings).set("mcp:mealie", "mcp", {"secret": "x"})
    db.set_task_mcp_servers(settings.db_path, synced_task.id, ["mealie"])
    cap = {}

    def cli(argv, env, timeout):
        cap["argv"] = argv
        return 0, json.dumps({"result": json.dumps({"status": "ok", "items": []})}), ""

    run_task(settings, synced_task, run_cli=cli, slack=None)
    ai = cap["argv"].index("--allowedTools")
    assert "mcp__mealie" not in cap["argv"][ai + 1]               # gated out


def test_parse_tool_names_handles_multiline_json():
    body = '{\n  "result": {\n    "tools": [\n      {"name": "search"},\n      {"name": "get"}\n    ]\n  }\n}'
    assert mcp_runtime._parse_tool_names(body) == ["search", "get"]


def test_register_client_surfaces_registration_error():
    """A token-gated endpoint returning 401 surfaces the status in the message."""
    def pj(url, obj, headers=None):
        return 401, {"error": "invalid_token"}
    cid, _sec, msg = mcp_runtime.register_client("https://as/reg", "uri", "U", "s", post_json=pj)
    assert cid is None and "401" in msg

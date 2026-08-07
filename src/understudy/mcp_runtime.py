"""Understudy — MCP server runtime (auth, config generation, tool gating).

Turns the MCP servers you've registered into something a headless `claude -p` run
can actually use: mint a fresh auth token, write a per-task `.mcp.json` (the base
browser config plus the servers this task is bound to), and compute the
server-level tool grants — respecting each server's **read/write toggle**.

Gating (the safety rule): a **read** server's tools are always available to a
bound task; a **write** server's tools are included only when the run is not
read-only *and* the task's own mode is write (the two-lock model). A gated-out
server is omitted from the config entirely — no token minted, not even connected.

The HTTP calls (token mint, tool discovery) are injected so tests never touch the
network. Secrets come from the vault at point of use and are never logged.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from . import db, resolve
from .config import Settings
from .logging_setup import get_logger
from .models import McpServer, Task, TaskMode
from .vault import Vault

log = get_logger("mcp")

# A real User-Agent is required: some proxies/WAFs in front of an IdP (Cloudflare,
# Authentik outposts) reject the default "Python-urllib" UA with a 403.
_UA = "understudy-mcp/1.0"

# post_fn(url, form_dict) -> (status, response_dict)   [form-urlencoded, for token endpoints]
PostFn = Callable[[str, dict], "tuple[int, dict]"]
# get_json_fn(url) -> (status, dict)                    [JSON GET, for OAuth metadata discovery]
GetJsonFn = Callable[[str], "tuple[int, dict]"]
# post_json_fn(url, obj) -> (status, dict)              [JSON POST, for RFC 7591 registration]
PostJsonFn = Callable[[str, dict], "tuple[int, dict]"]


def _default_post(url: str, form: dict) -> "tuple[int, dict]":
    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded", "User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=20) as resp:  # nosec - configured token endpoint
        body = resp.read().decode("utf-8")
        try:
            return resp.status, json.loads(body)
        except json.JSONDecodeError:
            return resp.status, {"error": "non-json", "raw": body[:200]}


def _default_get_json(url: str) -> "tuple[int, dict]":
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # nosec - .well-known discovery
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, {}
    except (json.JSONDecodeError, urllib.error.URLError):
        return 0, {}


def _default_post_json(url: str, obj: dict, headers: "dict | None" = None) -> "tuple[int, dict]":
    data = json.dumps(obj).encode("utf-8")
    h = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": _UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, method="POST", headers=h)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # nosec - discovered registration ep
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}
    except (json.JSONDecodeError, urllib.error.URLError) as e:
        return 0, {"error": str(e)}


def _origin(url: str) -> str:
    p = urllib.parse.urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def _well_known(url: str, suffix: str) -> str:
    """RFC 8414 / 9728 path-aware well-known: insert `/.well-known/<suffix>` between the host
    and the path (e.g. https://host/v1/x → https://host/.well-known/<suffix>/v1/x). Providers
    like Atlassian path-scope their metadata this way; the plain `<url>/.well-known/...` form
    (below) is the other common layout, so we try both."""
    p = urllib.parse.urlparse(url)
    path = p.path.rstrip("/")
    return f"{p.scheme}://{p.netloc}/.well-known/{suffix}" + (path if path else "")


def _probe_www_authenticate(mcp_url: str) -> Optional[str]:
    """RFC 9728: an unauthenticated request to the MCP endpoint returns 401 with a
    `WWW-Authenticate: ... resource_metadata="<url>"` header naming the exact metadata doc.
    This is the authoritative locator; used as a fallback when the guessed well-known 404s."""
    try:
        req = urllib.request.Request(mcp_url, headers={"Accept": "application/json", "User-Agent": _UA})
        urllib.request.urlopen(req, timeout=15)  # nosec - discovery probe of the configured MCP url
    except urllib.error.HTTPError as e:
        m = re.search(r'resource_metadata="([^"]+)"', e.headers.get("WWW-Authenticate", "") or "")
        return m.group(1) if m else None
    except Exception:
        return None
    return None


def discover_oauth(mcp_url: str, get_json: GetJsonFn = _default_get_json,
                   probe: Callable[[str], Optional[str]] = _probe_www_authenticate
                   ) -> "tuple[Optional[dict], str]":
    """MCP-spec OAuth discovery (RFC 9728 + RFC 8414): from an MCP server URL, find its
    authorization server and endpoints. Returns (metadata, message) where metadata has
    authorization_endpoint / token_endpoint / registration_endpoint / scopes_supported."""
    # 1) protected-resource metadata → the authorization server issuer. Try, in order: the
    #    path-aware well-known (RFC 9728), the origin-scoped form, the path-appended form,
    #    then the 401 WWW-Authenticate hint as a last resort.
    issuer, scopes = None, []
    candidates = [
        _well_known(mcp_url, "oauth-protected-resource"),
        _origin(mcp_url) + "/.well-known/oauth-protected-resource",
        mcp_url.rstrip("/") + "/.well-known/oauth-protected-resource",
    ]
    for cand in candidates:
        status, meta = get_json(cand)
        if status == 200 and meta.get("authorization_servers"):
            issuer, scopes = meta["authorization_servers"][0], meta.get("scopes_supported", [])
            break
    if not issuer:
        probed = probe(mcp_url)
        if probed:
            status, meta = get_json(probed)
            if status == 200 and meta.get("authorization_servers"):
                issuer, scopes = meta["authorization_servers"][0], meta.get("scopes_supported", [])
    if not issuer:
        return None, "could not find the server's OAuth metadata (/.well-known/oauth-protected-resource)"
    # 2) authorization-server metadata → the actual endpoints (path-aware + path-appended forms)
    for cand in (_well_known(issuer, "oauth-authorization-server"),
                 issuer.rstrip("/") + "/.well-known/oauth-authorization-server",
                 _well_known(issuer, "openid-configuration"),
                 issuer.rstrip("/") + "/.well-known/openid-configuration"):
        status, meta = get_json(cand)
        if status == 200 and meta.get("authorization_endpoint") and meta.get("token_endpoint"):
            return {
                "authorization_endpoint": meta["authorization_endpoint"],
                "token_endpoint": meta["token_endpoint"],
                "registration_endpoint": meta.get("registration_endpoint", ""),
                "scopes_supported": meta.get("scopes_supported", scopes),
            }, "discovered"
    return None, f"found the authorization server ({issuer}) but not its endpoint metadata"


def register_client(registration_endpoint: str, redirect_uri: str, client_name: str,
                    scope: str, initial_access_token: str = "",
                    post_json: PostJsonFn = _default_post_json) -> "tuple[Optional[str], Optional[str], str]":
    """RFC 7591 dynamic client registration. Returns (client_id, client_secret, message).
    client_secret may be None for a public client. ``initial_access_token`` is sent as a
    Bearer header when set — some registration endpoints are protected (RFC 7591 §3) and
    reject unauthenticated registration with 401; open endpoints (e.g. Atlassian) need none."""
    if not registration_endpoint:
        return None, None, "the authorization server does not support dynamic registration"
    body = {
        "client_name": client_name, "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "client_secret_post",
        "scope": scope,
    }
    headers = {"Authorization": f"Bearer {initial_access_token}"} if initial_access_token else None
    try:
        status, resp = post_json(registration_endpoint, body, headers)
    except Exception as exc:
        return None, None, f"registration failed: {exc}"
    cid = resp.get("client_id")
    if status not in (200, 201) or not cid:
        return None, None, f"registration returned {status}: {resp.get('error', 'error')}"
    return str(cid), (resp.get("client_secret") or None), "registered"


def server_secret(settings: Settings, name: str) -> str:
    """The secret (app-password / bearer token) for a server, from the vault."""
    v = Vault(settings).get(f"mcp:{name}") or {}
    return str(v.get("secret", ""))


def mint_token(server: McpServer, secret: str, post_fn: PostFn = _default_post) -> Optional[str]:
    """Mint an access token for an m2m (client-credentials) server. Returns the
    bearer string or None on failure (logged, never raises into a run)."""
    a = server.auth or {}
    endpoint = a.get("token_endpoint", "")
    if not endpoint:
        log.warning("mcp %s: no token_endpoint configured", server.name)
        return None
    form = {
        "grant_type": "client_credentials",
        "client_id": a.get("client_id", ""),
        "scope": a.get("scope", "openid") or "openid",
    }
    if a.get("username"):
        form["username"] = a["username"]
        form["password"] = secret
    else:
        form["client_secret"] = secret
    try:
        status, resp = post_fn(endpoint, form)
    except Exception as exc:
        log.error("mcp %s: token mint failed: %s", server.name, exc)
        return None
    token = resp.get("access_token")
    if status != 200 or not token:
        log.error("mcp %s: token endpoint returned status=%s error=%s",
                  server.name, status, resp.get("error"))
        return None
    return str(token)


def _refresh_tokens(server: McpServer, refresh_token: str, client_secret: str,
                    post_fn: PostFn = _default_post) -> "tuple[Optional[str], Optional[str]]":
    """Exchange a refresh token for a fresh access token. Returns (access_token, new_refresh
    _token). new_refresh_token is set only when the provider ROTATES it (OAuth 2.1 / many DCR
    servers issue a new refresh token each time and invalidate the old one)."""
    a = server.auth or {}
    endpoint = a.get("token_endpoint", "")
    if not endpoint or not refresh_token:
        return None, None
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": a.get("client_id", ""), "client_secret": client_secret}
    try:
        status, resp = post_fn(endpoint, form)
    except Exception as exc:
        log.error("mcp %s: oauth refresh failed: %s", server.name, exc)
        return None, None
    token = resp.get("access_token")
    if status != 200 or not token:
        log.error("mcp %s: oauth refresh returned status=%s error=%s — may need Reconnect",
                  server.name, status, resp.get("error"))
        return None, None
    return str(token), (resp.get("refresh_token") or None)


def refresh_access_token(server: McpServer, refresh_token: str, client_secret: str,
                         post_fn: PostFn = _default_post) -> Optional[str]:
    """Fresh access token from a stored refresh token (access token only; see _refresh_tokens
    for rotation)."""
    return _refresh_tokens(server, refresh_token, client_secret, post_fn=post_fn)[0]


def exchange_code_for_tokens(server: McpServer, code: str, code_verifier: str,
                             redirect_uri: str, client_secret: str,
                             post_fn: PostFn = _default_post) -> "tuple[Optional[str], str]":
    """Exchange an authorization code (from the consent redirect) for tokens, capturing the
    long-lived refresh_token. Returns (refresh_token, message); refresh_token is None on
    failure. Used once by the /oauth/callback route when the owner connects a server."""
    a = server.auth or {}
    endpoint = a.get("token_endpoint", "")
    if not endpoint:
        return None, "no token endpoint configured"
    form = {"grant_type": "authorization_code", "code": code,
            "client_id": a.get("client_id", ""), "client_secret": client_secret,
            "redirect_uri": redirect_uri, "code_verifier": code_verifier}
    try:
        status, resp = post_fn(endpoint, form)
    except Exception as exc:
        return None, f"token exchange failed: {exc}"
    if status != 200:
        return None, f"provider returned {status}: {resp.get('error', 'error')}"
    rt = resp.get("refresh_token")
    if not rt:
        return None, ("no refresh_token returned — the provider needs offline access "
                      "(e.g. access_type=offline + prompt=consent, or an offline_access scope)")
    return str(rt), "connected"


def authorization_header(settings: Settings, server: McpServer,
                         post_fn: PostFn = _default_post) -> Optional[str]:
    """Build the `Authorization` header value for a server, or None if no auth."""
    if server.auth_kind == "none":
        return None
    if server.auth_kind in ("oauth2", "oauth_dcr"):
        v = Vault(settings).get(f"mcp:{server.name}") or {}
        refresh = str(v.get("refresh_token", ""))
        if not refresh:  # registered but not yet authorized — owner must click Connect
            log.warning("mcp %s: %s not connected (no refresh token yet) — use Connect",
                        server.name, server.auth_kind)
            return None
        token, rotated = _refresh_tokens(server, refresh, str(v.get("secret", "")), post_fn=post_fn)
        if rotated and rotated != refresh:  # persist a rotated refresh token or the next run breaks
            v["refresh_token"] = rotated
            Vault(settings).set(f"mcp:{server.name}", "mcp", v)
            log.info("mcp %s: refresh token rotated", server.name)
        return f"Bearer {token}" if token else None
    secret = server_secret(settings, server.name)
    if server.auth_kind == "bearer":
        return f"Bearer {secret}" if secret else None
    if server.auth_kind == "m2m":
        if not secret:  # misconfigured — skip early rather than call the IdP with an empty credential
            log.warning("mcp %s: m2m auth configured but no secret in the vault; skipping", server.name)
            return None
        token = mint_token(server, secret, post_fn=post_fn)
        return f"Bearer {token}" if token else None
    return None


def _server_entry(settings: Settings, server: McpServer, post_fn: PostFn) -> Optional[dict]:
    entry: dict = {"type": "http", "url": server.url}
    auth = authorization_header(settings, server, post_fn=post_fn)
    if server.auth_kind != "none":
        if not auth:  # auth required but unavailable — skip the server this run
            log.warning("mcp %s: no usable auth; skipping for this run", server.name)
            return None
        entry["headers"] = {"Authorization": auth}
    return entry


def is_usable(settings: Settings, server: McpServer, task: Task, execute: bool = False) -> bool:
    """Read servers are always usable by a bound task. A WRITE server's tools are granted
    only when the run is read/write AND the task's mode is write (two locks) AND this is an
    approved EXECUTE run — so a plan run holds no write-server tools and can't change anything."""
    if not server.enabled:
        return False
    if not server.is_write:
        return True
    return (execute and (not resolve.effective_read_only(settings))
            and task.mode == TaskMode.WRITE)


def bound_usable_servers(settings: Settings, task: Task, execute: bool = False) -> list[McpServer]:
    out = []
    for name in db.list_task_mcp_servers(settings.db_path, task.id or 0):
        s = db.get_mcp_server(settings.db_path, name)
        if s and is_usable(settings, s, task, execute):
            out.append(s)
    return out


def tool_grants(servers: list[McpServer]) -> list[str]:
    """Server-level grants (`mcp__<name>`) — allows all of a server's tools."""
    return [f"mcp__{s.name}" for s in servers]


def _base_config(settings: Settings) -> dict:
    if settings.mcp_config and settings.mcp_config.exists():
        try:
            return json.loads(settings.mcp_config.read_text())
        except (OSError, json.JSONDecodeError):
            log.warning("could not read base mcp_config %s", settings.mcp_config)
    return {"mcpServers": {}}


def prepare(settings: Settings, task: Task,
            post_fn: PostFn = _default_post,
            execute: bool = False) -> "tuple[Optional[Path], list[str], bool]":
    """Produce (mcp_config_path, tool_grants, is_temp) for a run.

    If the task has no usable bound MCP servers, returns the base config path (or
    None) with no extra grants. Otherwise writes a merged, run-specific config
    (base + servers with fresh auth headers) to a container-local temp file and
    returns it; the caller deletes it after the run (is_temp=True). It holds live
    tokens, so it's written to /tmp (container-local), NOT the host-mounted data
    volume — the credential never touches the host disk.
    """
    servers = bound_usable_servers(settings, task, execute)
    # The document sandbox (phase 2b) is a built-in local MCP server, added whenever the task
    # holds the read-safe `documents` capability — independent of any bound remote servers.
    wants_compute = "documents" in getattr(task, "capabilities", [])
    # Cookie sealing (phase 2a): when on, we must rewrite the base config's stdio playwright
    # entry to the separate-uid SSE server, so a temp config is always needed.
    if not servers and not wants_compute and not settings.isolate_browser:
        base = settings.mcp_config if (settings.mcp_config and settings.mcp_config.exists()) else None
        return base, [], False

    config = _base_config(settings)
    config.setdefault("mcpServers", {})
    if settings.isolate_browser and "playwright" in config.get("mcpServers", {}):
        # Replace the agent-spawned stdio browser with the separate-uid SSE server it must
        # connect to instead (it can then drive the browser but not read the profile files).
        from . import browser_server
        config["mcpServers"]["playwright"] = {"type": "http", "url": browser_server.mcp_url(settings)}
    included = []
    for s in servers:
        entry = _server_entry(settings, s, post_fn)
        if entry is not None:
            config["mcpServers"][s.name] = entry
            included.append(s)

    extra_grants: list[str] = []
    if wants_compute:
        config["mcpServers"]["compute"] = _compute_server_entry(settings)
        extra_grants.append("mcp__compute")

    fd, tmp = tempfile.mkstemp(prefix=f"understudy-mcp-{task.id or 'x'}-", suffix=".json")
    os.close(fd)
    path = Path(tmp)
    try:
        path.write_text(json.dumps(config, indent=2))
        path.chmod(0o600)  # holds live bearer tokens
        # When the agent runs privilege-dropped it must still be able to READ this
        # config (the agent legitimately uses these tokens). Hand ownership to the agent
        # uid; mode stays 0600 so no other user can read the bearer tokens. Best-effort:
        # if we're not root (dev/test) the agent runs as root too and can read it anyway.
        if settings.drop_privileges and os.geteuid() == 0:
            os.chown(path, settings.agent_uid, settings.effective_agent_gid)
    except OSError:
        path.unlink(missing_ok=True)  # don't leak the temp file if the write fails
        raise
    grants = tool_grants(included) + extra_grants
    log.info("mcp prepare task=%s servers=%s grants=%s",
             task.name, [s.name for s in included] + (["compute"] if wants_compute else []), grants)
    return path, grants, True


def _compute_server_entry(settings: Settings) -> dict:
    """The built-in stdio MCP server that bridges the agent to the air-gapped compute sidecar.
    Spawned as a child of the agent; forwards run_python/run_shell to COMPUTE_URL. env is set
    explicitly so it works regardless of how Claude Code passes the parent environment."""
    return {
        "command": "python3",
        "args": ["-m", "understudy.compute_mcp"],
        "env": {
            "COMPUTE_URL": os.environ.get("COMPUTE_URL", "http://compute:8901"),
            "COMPUTE_TOKEN": os.environ.get("COMPUTE_TOKEN", ""),
            "COMPUTE_WORKSPACE": str(settings.agent_work_base.resolve()),
        },
    }


# --- tool discovery (for the "Test connection" UI; not used during runs) -------
def discover_tools(settings: Settings, server: McpServer,
                   opener: Optional[Callable] = None,
                   post_fn: PostFn = _default_post) -> "tuple[bool, list[str], str]":
    """Do the MCP handshake and list tool names. Returns (ok, tool_names, message).

    `opener` is injected in tests; by default uses urllib for the streamable-HTTP
    MCP calls (initialize -> tools/list)."""
    auth = authorization_header(settings, server, post_fn=post_fn)
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "User-Agent": _UA}
    if auth:
        headers["Authorization"] = auth

    def _call(body: dict, extra_headers: dict) -> "tuple[int, str, dict]":
        h = dict(headers)
        h.update(extra_headers)
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(server.url, data=data, method="POST", headers=h)
        _open = opener or urllib.request.urlopen
        with _open(req, timeout=20) as resp:  # nosec - configured MCP url
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers)

    try:
        _, body, rhdrs = _call(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "understudy", "version": "1.0"}}}, {})
        sid = rhdrs.get("mcp-session-id") or rhdrs.get("Mcp-Session-Id", "")
        sess = {"Mcp-Session-Id": sid} if sid else {}
        _call({"jsonrpc": "2.0", "method": "notifications/initialized"}, sess)
        _, tbody, _ = _call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sess)
        names = _parse_tool_names(tbody)
        return True, names, f"connected ({len(names)} tools)"
    except Exception as exc:
        return False, [], f"failed: {str(exc)[:200]}"


def _parse_tool_names(body: str) -> list[str]:
    # Try the whole body first (pretty-printed / multi-line JSON), then each line
    # (compact JSON or an SSE `data:` frame).
    for candidate in (body, *body.splitlines()):
        candidate = candidate.strip()
        if candidate.startswith("data:"):
            candidate = candidate[5:].strip()
        if not candidate:
            continue
        try:
            d = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        tools = (d.get("result") or {}).get("tools")
        if tools is not None:
            return [t.get("name", "") for t in tools if t.get("name")]
    return []

#!/usr/bin/env python3
"""A throwaway local OAuth2 provider + bearer-protected MCP endpoint, to prove Understudy's
interactive-OAuth MCP machinery end-to-end over REAL HTTP without any external provider.

Endpoints (127.0.0.1:8898):
  GET  /authorize  -> auto-consents, redirects to redirect_uri?code=DUMMYCODE&state=...
  POST /token      -> authorization_code -> {access_token, refresh_token}; refresh_token -> {access_token}
  POST /mcp        -> minimal MCP (initialize/tools/list/tools/call 'ping'); requires Bearer AT-*
"""
from __future__ import annotations
import json, os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("DUMMY_OAUTH_PORT", "8898"))
CODE = "DUMMYCODE"
REFRESH = "RT-DUMMY"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, obj, ctype="application/json", headers=None):
        body = (json.dumps(obj) if isinstance(obj, (dict, list)) else obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        # --- MCP-spec discovery (RFC 9728 + RFC 8414) for the DCR flow ---
        if u.path == "/.well-known/oauth-protected-resource":
            return self._send(200, {"resource": f"http://127.0.0.1:{PORT}/mcp",
                                    "authorization_servers": [f"http://127.0.0.1:{PORT}"],
                                    "scopes_supported": ["read:things"]})
        if u.path == "/.well-known/oauth-authorization-server":
            return self._send(200, {
                "issuer": f"http://127.0.0.1:{PORT}",
                "authorization_endpoint": f"http://127.0.0.1:{PORT}/authorize",
                "token_endpoint": f"http://127.0.0.1:{PORT}/token",
                "registration_endpoint": f"http://127.0.0.1:{PORT}/register",
                "scopes_supported": ["read:things", "offline_access"]})
        if u.path == "/authorize":
            q = parse_qs(u.query)
            redirect = q.get("redirect_uri", [""])[0]
            state = q.get("state", [""])[0]
            # auto-consent: bounce straight back with an auth code
            self.send_response(302)
            self.send_header("Location", f"{redirect}?code={CODE}&state={state}")
            self.end_headers()
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n).decode()
        # --- RFC 7591 dynamic client registration (DCR) ---
        if u.path == "/register":
            return self._send(201, {"client_id": "dyn-client-123", "client_secret": "dyn-secret-456",
                                    "token_endpoint_auth_method": "client_secret_post"})
        if u.path == "/token":
            form = {k: v[0] for k, v in parse_qs(raw).items()}
            gt = form.get("grant_type")
            if gt == "authorization_code":
                if form.get("code") != CODE or not form.get("code_verifier"):
                    return self._send(400, {"error": "invalid_grant"})
                return self._send(200, {"access_token": "AT-init", "refresh_token": REFRESH,
                                        "token_type": "Bearer", "expires_in": 3600})
            if gt == "refresh_token":
                # accept the original OR the rotated token; ROTATE (OAuth 2.1 style) on each use
                if form.get("refresh_token") not in (REFRESH, REFRESH + "-rot"):
                    return self._send(400, {"error": "invalid_grant"})
                return self._send(200, {"access_token": "AT-fresh", "refresh_token": REFRESH + "-rot",
                                        "token_type": "Bearer", "expires_in": 3600})
            return self._send(400, {"error": "unsupported_grant_type"})
        if u.path == "/mcp":
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer AT-"):
                return self._send(401, {"error": "unauthorized"})
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                return self._send(400, {"error": "bad json"})
            method, mid = msg.get("method"), msg.get("id")
            if method == "initialize":
                return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {
                    "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "dummy-oauth-mcp", "version": "1.0"}}},
                    headers={"Mcp-Session-Id": "sess-1"})
            if method == "notifications/initialized":
                return self._send(202, "")
            if method == "tools/list":
                return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {"tools": [
                    {"name": "ping", "description": "returns pong",
                     "inputSchema": {"type": "object", "properties": {}}}]}})
            if method == "tools/call":
                return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": "pong from dummy-oauth-mcp"}]}})
            return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {}})
        self._send(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"[dummy_oauth] provider+mcp on 127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()

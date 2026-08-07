# Connecting Understudy to OAuth-protected MCP servers

This is the hard-won playbook for giving Understudy's **headless** agent access to
a remote MCP server that's protected by OAuth — using **machine-to-machine (M2M)
client-credentials**, so there's **no browser, no user, no noVNC** at runtime.

It took a long time to work out because several things are non-obvious and fail
with unhelpful errors. The working recipe is short; the reasons it kept failing
are worth reading so you don't repeat them.

Validated end-to-end against a self-hosted **Memory Vault** MCP server behind
**Authentik**. The same pattern applies to any OAuth MCP server whose identity
provider supports client-credentials with service accounts.

---

## TL;DR — the working recipe

1. **You need the identity provider (IdP) to support M2M.** Authentik does, via
   **service accounts** + **app-password tokens** (not plain client_id/secret).
2. **The token must be issued by the provider the target server trusts** — so use
   that server's existing OAuth provider `client_id`, *not* a new provider's. The
   token's `iss` claim has to match what the server validates.
3. **Authenticate as a service account** with its **app-password token** (a long
   generated string from *Tokens*, not a password you typed).
4. Understudy mints the token at runtime and passes it as an
   `Authorization: Bearer` header in `.mcp.json`. Claude Code supports this.

Concretely, the token request that works:

```bash
curl -s -X POST https://<authentik-host>/application/o/token/ \
  -d grant_type=client_credentials \
  -d client_id=<TARGET_SERVER_PROVIDER_CLIENT_ID> \
  -d username=<SERVICE_ACCOUNT_USERNAME> \
  -d password=<APP_PASSWORD_TOKEN> \
  -d scope=openid
```

`.mcp.json` entry Understudy generates:

```json
{
  "mcpServers": {
    "memory-vault": {
      "type": "http",
      "url": "https://<server>/mcp",
      "headers": { "Authorization": "Bearer <minted-access-token>" }
    }
  }
}
```

---

## Authentik setup (step by step, what actually worked)

1. **Use the target server's existing OAuth2/OpenID provider.** Do **not** create a
   new provider for the client — the server only trusts tokens whose issuer is its
   own provider (`.../application/o/<server-slug>/`). A separate provider yields a
   different `iss` and the server rejects it (401 `invalid_token`).
   - You still need that provider's **client_id** (from its config). It advertises
     `client_credentials` in `grant_types_supported` — check its
     `/.well-known/openid-configuration`.

2. **Create ONE service account** for Understudy: Directory → Users → Create
   Service Account. Name it generically (e.g. `understudy-mcp`) — one account can
   serve multiple MCP servers, because the *client_id* (not the account) selects
   which server's issuer the token carries.
   - User **type must be `Service account`**.

3. **Create an App password token** for that account: Directory → **Tokens and App
   passwords** → Create → User: the service account, **Intent: `App password`**.
   Then **copy the key from the token's row** (clipboard icon) — it's a long string
   (~40–60 chars). *This is the `password` in the token request.*

4. **Bind the service account to the target application** (so it's authorized for
   that app): the server's Application → Bindings → add the service account (a
   direct user binding is simplest), or add it to an allowed group. With policy
   engine mode **ALL**, make sure it isn't blocked by an existing policy.

That's it. No noVNC, no interactive consent.

---

## The gotchas that cost us hours (read these)

1. **Headless does NOT inherit your Claude account's connectors.** Your daily
   Claude shows Memory Vault/Mealie/etc. because those are **claude.ai account
   connectors**, OAuth'd once in a browser and stored server-side in your account.
   A headless `claude -p` authenticated with a **setup token** does *not* pull
   them — it only sees servers configured locally (`.mcp.json`). Proven: host
   `claude mcp list` shows all connectors; the container shows only Playwright.
   → So you must configure the server explicitly in `.mcp.json`; you can't rely on
   account sync.

2. **`claude -p` doesn't even surface account connectors on an account-authed host.**
   The connectors live in the *interactive* Claude experience, not one-shot print
   mode. Unattended automation is inherently non-interactive → you provide the
   token explicitly. (This is also why "just don't use headless" isn't an option:
   you can't cron an interactive session.)

3. **Authentik client-credentials is NOT `client_id` + `client_secret`.** That
   returns `invalid_grant`. Authentik does M2M through **service accounts**:
   `client_id` + `username` (service account) + `password` (**app-password
   token**). This is the single biggest time-sink — the standard OAuth shape
   doesn't apply.

4. **The `password` must be a real app-password TOKEN, not a typed password.** A
   password set on the user-edit form is *not* it. Symptom: `invalid_grant` on the
   token endpoint **and** 403 from the Authentik API when you test the credential
   with HTTP Basic. The real app-password comes from Directory → Tokens and App
   passwords (Intent: App password) and is long. A short (~20-char) value is a
   red flag that you grabbed the wrong thing.

5. **The issuer must match — use the target server's provider client_id.** A token
   minted from a *different* provider (even a fresh "understudy" one) has
   `iss: .../understudy-.../` and the server rejects it 401 `invalid_token`. Using
   the target server's own provider client_id yields `iss: .../<server>/`, which it
   trusts. One service account can still be reused across servers — vary the
   client_id per request.

6. **A "userless" service token is fine — don't assume otherwise.** We feared a
   "memory vault" would require a real user (`sub` = a service account, not a
   person). It did **not** — Memory Vault accepted the service token. Don't
   pre-emptively rule out M2M on this basis; test it.

7. **MCP Streamable-HTTP needs a session handshake before `tools/list`.** Hitting
   `/mcp` with `tools/list` directly returns `400 "Missing session ID"` — that's a
   **protocol** error, **not auth**. You must `initialize` first (the response sets
   an `Mcp-Session-Id` header), send `notifications/initialized`, then include that
   header on subsequent calls. A 400 "Missing session ID" means **auth already
   passed** — do not read it as a failure.

8. **Set a real `User-Agent` on the token request.** A WAF/proxy in front of the
   IdP (Cloudflare, an Authentik outpost) rejects the default `Python-urllib` UA
   with **403 Forbidden** — even though `curl` works. Symptom: token mint 403s from
   your app but succeeds from a shell. Understudy sends `User-Agent: understudy-mcp/1.0`.

---

## How to tell auth from protocol errors (a debugging map)

| Symptom | Meaning | Fix |
|---|---|---|
| Token endpoint `invalid_grant` | Wrong credential/shape for Authentik M2M | Use service account + **app-password token** (gotcha #3/#4) |
| Authentik API `403` on `users/me` (Basic auth) | The credential isn't a valid app-password | Get the real app-password token (gotcha #4) |
| MCP server `401 invalid_token` | Auth failed — usually issuer/audience mismatch | Mint from the target server's provider client_id (gotcha #5) |
| MCP server `400 "Missing session ID"` | **Auth OK**; MCP session not initialized | Do the `initialize` handshake first (gotcha #7) |
| Token endpoint `403` from app but `curl` works | WAF blocking the `Python-urllib` UA | Send a real `User-Agent` (gotcha #8) |
| MCP server `200` on `tools/list` | ✅ fully working | — |

---

## Verification commands (reproducible)

Mint + decode (confirm `iss` matches the server), then the MCP handshake:

```bash
A=https://<authentik-host>; MV=https://<server>/mcp
TOKEN=$(curl -s "$A/application/o/token/" -d grant_type=client_credentials \
  -d client_id=<CLIENT_ID> -d username=<SA_USER> -d password=<APP_PASSWORD> -d scope=openid \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

# decode claims — iss should be the server's provider
python3 -c "import base64,json,sys;p='$TOKEN'.split('.')[1];p+='='*(-len(p)%4);print(json.loads(base64.urlsafe_b64decode(p)))"

# MCP handshake: initialize -> capture Mcp-Session-Id -> tools/list
curl -s -D /tmp/h -o /dev/null -X POST "$MV" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"understudy","version":"1.0"}}}'
SID=$(grep -i '^mcp-session-id:' /tmp/h | tr -d '\r' | cut -d' ' -f2)
curl -s -X POST "$MV" -H "Authorization: Bearer $TOKEN" -H "Mcp-Session-Id: $SID" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"notifications/initialized"}'
curl -s -X POST "$MV" -H "Authorization: Bearer $TOKEN" -H "Mcp-Session-Id: $SID" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
```

---

## Security & the read-only model

- Adding an MCP server hands the unattended agent that server's tools. Per
  Understudy's model, **treat every MCP server as write-capable by default**
  (gated: blocked in read-only mode) and **allowlist only the specific read tools**
  you've verified are safe.
- Example — Memory Vault's tools split cleanly:
  - **Read (allowlist):** `search_notes`, `search_notes_more`, `get_note`,
    `list_notes_by_metadata`
  - **Write (keep gated):** `update_project_note`, `save_chat_history`
- **Scope the Authentik service account to read-only** where possible — the
  strongest mitigation: even a hijacked agent can't write what the token can't.
- Store the client_id / service-account username / **app-password** in the
  **vault**, never in the agent prompt or logs. Mint the access token at run time
  (they expire; refresh per run).

---

## Using it in Understudy (the feature)

This is now built into Understudy — you manage it entirely from the dashboard:

- **MCP tab:** add a server (name, URL, auth) with a **read/write toggle you
  choose** — a `read` server's tools are available to any bound task; a `write`
  server's tools are gated (read/write mode + a write task). Default is `write`.
  A **Test** button does the handshake and lists the server's tools.
- **Auth kinds:**
  - `none` — an open server.
  - `bearer` — a static token you paste (stored in the vault).
  - `m2m` — client-credentials (token endpoint + client_id + service-account
    username + scope; the app-password goes in the vault). Best for a self-hosted
    server behind an IdP that supports service accounts (Authentik). **This doc's
    detailed recipe.**
  - `oauth2` — interactive sign-in with a client **you** register (authorize + token
    endpoints + client_id/secret). For providers that require user consent
    (Google, an Authentik *user* app). See *Interactive OAuth* below.
  - `oauth_dcr` — **zero-config**: paste the server URL and click Connect.
    Understudy auto-discovers the OAuth metadata (RFC 9728 / 8414) and dynamically
    registers a client (RFC 7591). For spec-compliant public servers (Atlassian,
    Notion, Linear, Sentry, …). See *Interactive OAuth* below.
- **Per-task binding:** on a task's page, tick which MCP servers it may use.
- **At run time:** Understudy mints a fresh token, writes a run-specific `.mcp.json`
  (base browser config + the bound, *usable* servers with bearer headers), grants
  `mcp__<name>` at the server level, runs the agent, and deletes the temp config
  (it holds a live token). Gated-out servers are omitted entirely — no token minted.

Tool namespacing is `mcp__<server-name>__<tool>`; Understudy grants whole servers
(`mcp__<server-name>`) rather than individual tools.

## Interactive OAuth (`oauth2` and `oauth_dcr`)

For servers that require a **user** to consent (rather than a service account),
Understudy runs the authorization-code flow with PKCE from the dashboard:

1. **`oauth2` (manual client):** you register an OAuth client with the provider and
   enter its authorize URL, token URL, client ID, and client secret. Register the
   redirect URI **`<OAUTH_REDIRECT_BASE>/oauth/callback`** with the provider first.
2. **`oauth_dcr` (auto):** you enter only the server URL. On Connect, Understudy
   discovers the endpoints and registers a client for you (no console setup). If the
   registration endpoint is token-gated (RFC 7591 §3), paste a **Registration token**
   in the server's form.
3. **Connect:** the dashboard redirects your browser to the provider, you consent,
   and the provider redirects back to the callback, where Understudy captures a
   **refresh token** and stores it in the vault. Each run mints a fresh access token
   from it (refresh-token rotation is persisted).

A refresh token is essential for unattended runs, so Understudy always requests
`offline_access` — **except** for Google-style providers that issue refresh tokens
via `access_type=offline` (in the server's *Authorize params*) and reject
`offline_access` as a scope. Set `OAUTH_REDIRECT_BASE` to the dashboard's public
URL so the callback matches what you registered.

> **Note on transports:** the `Test` button (and runs) use streamable-HTTP, so a
> server's URL must be its streamable-HTTP endpoint (e.g. `…/mcp`), not an SSE-only
> path (`…/sse`), which returns 404 to a POST.

## What's proven

- ✅ **End-to-end (curl):** Authentik M2M → correct issuer → Memory Vault accepts
  the service token → MCP `initialize` → `tools/list` returns 200.
- ✅ **Headless `claude -p` in the container:** with a bearer-header `.mcp.json`, the
  agent loads the server and calls its tools, returning real vault data
  (`is_error:false`, no permission denials).
- ✅ **The Understudy feature itself:** `mcp_runtime.prepare` mints a real token,
  writes the config, and the agent runs against it successfully — validated in the
  container end-to-end, plus a hermetic test suite (minting, auth, read/write
  gating, config generation, discovery, web routes, runner integration, the UA fix).

---

## When M2M is the wrong tool → noVNC / interactive fallback

M2M works when the IdP supports service accounts (Authentik does) and the server
accepts a userless token (Memory Vault does). For a server that **only** supports
interactive user consent (e.g. third-party connectors), you do the one-time
consent through the container's browser (**noVNC**) — the callback resolves
because the browser and Claude Code are co-located — and persist the user token.

The trigger is `claude mcp login <name>` (add `--no-browser` for a print-the-URL /
paste-the-redirect-back flow — the headless-friendly variant).

**Two gotchas we hit validating this path:**

1. **Claude Code's remote MCP OAuth requires Dynamic Client Registration (DCR,
   RFC 7591) by default — and Authentik doesn't support DCR.** A plain
   `claude mcp add --transport http <name> <url>` then fails with
   *"Incompatible auth server: does not support dynamic client registration."*

2. **Bypass DCR by supplying a pre-registered client.** `claude mcp add` accepts
   `--client-id`, `--client-secret` (or `MCP_CLIENT_SECRET` env), and
   `--callback-port`. With those, the server moves from the DCR error to
   `! Needs authentication` — ready for `claude mcp login`:
   ```bash
   MCP_CLIENT_SECRET=<secret> claude mcp add --transport http --scope user \
     --client-id <provider-client-id> --client-secret --callback-port 8123 \
     <name> https://<server>/mcp
   claude mcp login <name>          # opens consent (drive via noVNC), callback → localhost:8123
   ```

   **Requirement:** the provider must allow the callback redirect URI
   (`http://localhost:<callback-port>/callback`) — add it to the Authentik
   provider's allowed redirect URIs, or consent will fail after login.

3. **Persistence:** the OAuth'd token lives in the container's `~/.claude`, which
   is ephemeral — for production, persist that directory as a volume so headless
   runs keep the token across restarts.

Both options coexist; pick per server. For Authentik-fronted servers you control,
**M2M is simpler** (no redirect-URI juggling, no per-restart token) and is the
recommended path; the interactive route is the fallback for servers that only do
user consent.

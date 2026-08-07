# Architecture

```
                     ┌──────────────────────────────────────────────┐
  you ─► Slack    ◄───┤  findings · "re-login needed" alerts         │
  you ─► Claude   ───┤  MCP control server   pause · resume · delete │
  you ─► browser  ───┤  Web dashboard        tasks · runs · logs     │
                     └───────────────────────┬──────────────────────┘
                                             │
                             ┌───────────────▼───────────────┐
                             │            SQLite              │
                             │  tasks · prompt_versions ·     │
                             │  runs · findings · sessions    │
                             └───────────────┬───────────────┘
                                             │
                   ┌─────────────────────────▼─────────────────────────┐
                   │  Scheduler ─► Claude Code (your subscription)      │
                   │                   the reasoning brain             │
                   │     ├─ Playwright MCP → real Chromium              │
                   │     │     persistent profile · your logins        │
                   │     ├─ safety gate  (read-only by default)        │
                   │     └─ dedupe → store → notify                    │
                   └───────────────────────────────────────────────────┘
                       Docker  ·  your always-on cloud Linux box
```

## The modules (all under `src/understudy/`)

| Module | Responsibility |
|---|---|
| `config.py` | Load env into an immutable `Settings`. Secret redaction. Read-only default. |
| `logging_setup.py` | Structured logs with per-run ids + secret redaction. stdout + rotating file. |
| `models.py` | Plain dataclasses/enums shared everywhere. No I/O. |
| `db.py` | SQLite schema + DAO. No secret columns (enforced by a test). Append-only prompt history. |
| `vault.py` | Fernet-encrypted secret vault (write-only surface; decrypt at point-of-use). |
| `appconfig.py` / `resolve.py` | DB-backed settings + vault/DB-over-env resolution. |
| `webauth.py` | Dashboard password + `login_required`. |
| `safety.py` | The gate. Refuses write tasks in read-only mode; restricts the agent's tools; the read-only preamble. |
| `agent.py` | Shell out to Claude Code (`claude -p`), parse its JSON result. Subprocess is injectable. |
| `dedupe.py` | Fingerprint findings; classify NEW / CHANGED / SAME so we only alert on new. |
| `slack.py` | Compose and send Slack messages. HTTP is injectable. |
| `runner.py` | Orchestrate one run end-to-end: gate → agent → dedupe → store → session → notify. |
| `scheduler.py` | APScheduler; fire each task on its cron. |
| `control.py` | Task-management verbs (list/pause/resume/delete/run) — one impl, two front doors. |
| `mcp_server.py` | Minimal MCP stdio server exposing the control verbs. |
| `web.py` | Flask dashboard (localhost-only). |
| `cli.py` | `understudy` entry point (doctor/sync/run/schedule/serve/mcp/…). |

## The run, step by step (`runner.run_task`)

1. **Gate** — `safety.gate_task`. A write task in read-only mode is refused here,
   before the agent is ever invoked. Status → `blocked`, you're told on Slack.
2. **Agent** — `agent.run_agent` shells out to Claude Code with the task prompt,
   a read-only tool allowlist, and the Playwright MCP config. It reads back a
   single JSON object the agent prints (`status`, `summary`, `findings`).
3. **Interpret** — map the agent's status: `error`, `needs_login` (→ mark the
   session logged-out, ping Slack), or a normal result with findings.
4. **Dedupe** — each finding is classified NEW / CHANGED / SAME against the DB.
   Only NEW/CHANGED are "alertable". This is what keeps Understudy quiet.
5. **Store & notify** — the run is finished in the DB with a full transcript;
   Slack gets a message only if there's something new (or a problem).

Everything the runner touches is injected — the CLI subprocess and the Slack
client — so the whole pipeline is unit-tested without a browser, a subprocess,
or the network. That's why there are 63 fast, hermetic tests.

## Design invariants

- **Read-only by default, gated.** See [SECURITY.md](SECURITY.md).
- **No secrets in the database or in prompts or in logs.** Secrets live in the
  environment; site logins live in the browser profile on disk.
- **One database is the truth.** Scheduler, dashboard, and MCP server are views.
- **Localhost-only surfaces.** The dashboard and noVNC viewer bind to loopback;
  reach them over SSH.
- **Quiet by design.** No new finding, no notification.

## What's deliberately *not* here yet (later phases)

- Self-improvement (propose a better prompt) — Phase 3.
- Self-adaptation (rewrite own prompt on page change, versioned + approved) — Phase 4.
- Slack approval buttons over Socket Mode — Phase 3.
- Any write capability (email/sql/ssh/post) — gated off until you opt in.

The seams for these already exist (prompt-version history, the `author='self'`
field, the capability gate, the app-token slot), so adding them is additive.

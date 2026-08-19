# Understudy

*A self-hosted AI agent that runs your errands on a schedule — logging into your
accounts, watching the web, and reporting back — powered by your Claude
subscription, not a metered API.*

> A theatre never goes fully dark: one lamp is left burning on the empty stage
> overnight. Understudy is that lamp for your errands — it keeps watch while
> you're away and steps in on cue.

Understudy runs as a Docker service on an always-on machine. On a cron schedule
it wakes, drives a **real browser** into your logged-in accounts, performs the
task you defined — check messages, watch a listing, compile a digest, tailor a
document — and notifies you on **Slack** or **email** when something changes. All
reasoning is **Claude Code running on your subscription**, so there is no
per-token bill.

**Read-only by default.** Understudy may log in and read; it will not send, reply,
buy, post, or delete unless you deliberately grant a write capability — and even
then every action is *proposed for your approval* before it runs. See
[Security](#security).

---

## Features

- **Scheduled autonomy** — cron-driven tasks, each a headless `claude -p` run with a real browser.
- **Works inside your logged-in accounts** — a persistent, isolated browser profile holds your sessions; you sign in once through a live viewer.
- **Quiet notifications** — Slack and email-to-self, only when something changes or needs attention.
- **Write access, gated** — opt-in per task: the agent *proposes* actions, you *approve*, and one *execute* run carries out the batch. Approve and run straight from Slack.
- **MCP tool servers** — connect external tools (calendars, issue trackers, your own services) with `none`, `bearer`, `m2m` (client-credentials), interactive `oauth2`, or zero-config `oauth_dcr` (auto-discovery + dynamic registration). Each server is read/write-gated.
- **Self-improving prompts** — ask Claude to tighten a task's prompt; accept or decline; every version is kept.
- **Document workspace** — an air-gapped sandbox where a task can edit or generate real `.docx`/`.xlsx` files and deliver them to your inbox.
- **Tracked collections** — opt-in: keep a persistent, de-duplicated **catalog** of everything a task reports (jobs, listings, new issues…), one row per item, kept even after it drops off, with your own status/notes per row that a run never overwrites.
- **Defense in depth** — an encrypted secret vault, privilege-separated agent and browser processes, and a no-egress compute sidecar.
- **Dashboard, chat, and CLI** — a localhost web UI, an MCP control server ("pause the eBay task"), and a command line.

## How it works

| Component | Role |
|---|---|
| **Claude Code (headless)** | The reasoning engine. Runs on your subscription; does all planning and judgment. |
| **Playwright browser** | A real Chromium it drives, with a persistent profile that holds your logins. |
| **Scheduler** | Fires each task on its cron schedule. |
| **SQLite** | Single source of truth: tasks, prompt history, runs, findings, session health. |
| **Secret vault** | Fernet-encrypted store for tokens and site credentials. |
| **Compute sidecar** | An air-gapped, no-network container for document work. |
| **Dashboard** | A localhost web UI: tasks, runs with full logs, prompt history, sessions, MCP servers. |
| **Notifiers** | Slack and email-to-self — both "notify *you*" channels, never a third party. |

Full picture: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Requirements

- An always-on Linux host with **Docker** and **Docker Compose**.
- A **Claude Pro or Max subscription** (Understudy authenticates with a subscription OAuth token — no metered API billing).
- Optional: a Slack workspace + bot for notifications and approvals; a Gmail app password for email-to-self.

## Quickstart

Understudy is driven from its web dashboard — you don't hand-edit config files.
The only host setup is starting the container.

```bash
# 1. Build & run on your always-on box
docker compose up -d --build

# 2. Tunnel the dashboard (and the noVNC login viewer) to your laptop
ssh -L 8765:127.0.0.1:8765 -L 6080:127.0.0.1:6080 you@your-box

# 3. Open http://127.0.0.1:8765 and finish setup in the browser:
#    • First visit: choose a dashboard password.
#    • Settings:  paste your Claude token + (optional) Slack bot token.
#    • Tasks:     add a task (try "Ask Claude to improve this" on the prompt).
#    • Secrets:   store each site login (encrypted; never shown again).
#    • Sessions:  Authenticate → open http://127.0.0.1:6080/vnc.html, sign in
#                 and clear 2FA in the live browser, then Stop.

# 4. Watch it work
docker compose logs -f understudy
```

Get your subscription token on a machine with a browser: `claude setup-token`.

## Configuration

Everything is configured from the dashboard's **Settings**, which is authoritative.
A `.env` file is an optional convenience for seeding values on first boot (copy
[`.env.example`](.env.example)); once a value is set in the dashboard it wins.
Every variable, its default, and whether the dashboard overrides it is documented
in [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md).

For a deployment behind a reverse proxy (Traefik/Cloudflare/nginx), copy
[`docker-compose.override.yml.example`](docker-compose.override.yml.example) and
adapt it.

## Security

Understudy is read-only by default and gated by **two independent locks** — a task
can act on a site only if *both* the global safety mode and the task's own mode
allow it.

| Global mode | Task mode | Result |
|---|---|---|
| `read_only` | read | ✅ runs, read-only |
| `read_only` | write | 🚫 **blocked** — the global lock vetoes it |
| `read_write` | read | ✅ runs, read-only (a read task never writes) |
| `read_write` | write | ✅ gated write path (below) |

When both locks are open, a write task still never acts blind. On a normal run it
**proposes** the actions it wants to take (no write tools are granted); you
**approve** them (in the dashboard or from Slack); and one **execute** run carries
out exactly the approved batch. `web_write` (browser clicks) and `email_send`
(app-sent, allowlisted) work out of the box; `slack_write` / `calendar_write` /
`sql_write` / `ssh` are permission gates that also need a matching MCP server bound
to supply the tool.

The dashboard is password-protected with CSRF, brute-force lockout, and per-IP rate
limiting; secrets are encrypted at rest; the agent and browser run as separate
non-root users so the agent cannot read the cookie profile or the vault key; and
the document sandbox has no network egress. Read
[docs/SECURITY.md](docs/SECURITY.md) before enabling any write access.

## Notifications & approvals

Findings and alerts go to **Slack** and/or **email**, both locked to *you*. They're
quiet by design — you hear about changes, produced documents, and "couldn't check /
re-login needed" warnings, not every run. Email defaults to your own address;
optional Gmail plus-addressing (`you+tag@gmail.com`) lets you filter per task.

With a Slack app token (Socket Mode) configured, approvals are interactive: a
self-improved prompt, or a write task's proposed actions, arrive as **Approve /
Decline** buttons, and an approved batch gets a **Run approved** button — so you can
review and execute from your phone without opening the dashboard.

## Documentation

- **[docs/SETUP.md](docs/SETUP.md)** — end-to-end setup: Claude token, Slack bot, deploy, seed logins. Start here.
- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — how the pieces fit together.
- **[docs/TASKS.md](docs/TASKS.md)** — writing and managing tasks, capabilities, and the approval model.
- **[docs/SECURITY.md](docs/SECURITY.md)** — the read-only model, gating, isolation, and the credential firewall.
- **[docs/ENVIRONMENT.md](docs/ENVIRONMENT.md)** — every environment variable, its default, and dashboard precedence.
- **[docs/MCP_OAUTH.md](docs/MCP_OAUTH.md)** — connecting OAuth-protected MCP servers (`m2m`, interactive `oauth2`, and `oauth_dcr`).
- **[docs/DESIGN-tracked-collection.md](docs/DESIGN-tracked-collection.md)** — the persistent catalog (tracked collections): data model, sidecar wiring, dedupe, owner annotations.
- **[docs/TESTING.md](docs/TESTING.md)** — what's verified and how to re-run the live checks.

## Development

No Docker or browser needed to work on the code and run tests:

```bash
source activate.sh      # create .venv and install dependencies
understudy doctor       # sanity-check configuration
pytest                  # run the full hermetic test suite
```

`pytest` (or `./run-test.sh`) runs a hermetic suite that never touches the network
or a real browser. A pre-push git hook runs it and blocks a failing push. Useful
CLI verbs: `understudy run NAME`, `run-all`, `schedule`, `serve`, `mcp`, `status`.

> ⚠️ **Scheduling gotcha — use day *names* for a weekday cron.** Understudy schedules via
> APScheduler's `CronTrigger.from_crontab`, which reads a **numeric** day-of-week as
> **0 = Monday** (not standard cron's 0 = Sunday). So `0 7 * * 1,4` does **not** mean
> Mon/Thu — it fires **Tue/Fri**, a silent one-day shift. Write weekday schedules with
> **names** instead — `0 7 * * mon,thu`, `0 7 * * tue,wed,fri` — which resolve
> unambiguously. (Daily `* * *` schedules are unaffected.)

## License

**PolyForm Noncommercial License 1.0.0** — free to use, modify, and share for any
**noncommercial** purpose (personal, research, education, non-profits). Commercial
use is not granted by this license; see [LICENSE](LICENSE) for the full terms.

This makes Understudy *source-available*, not OSI "open source" (which cannot
restrict commercial use). For commercial licensing, contact the author.

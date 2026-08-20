# Environment variables

Understudy reads all configuration from environment variables (loaded from an
optional `.env` file, or injected by docker-compose). **None of it is required to
boot** — you can configure everything in the dashboard instead.

There are two kinds of variable, and the **Override** field below tells you which:

- **Seed (first boot only)** — copied into the database once, on the very first
  boot. After that the database owns the value and editing `.env` does nothing;
  change it in the dashboard. *(safety mode, self-edits, Slack channel, etc.)*
- **Live fallback** — read every time, used only when the dashboard/vault has no
  value. Editing `.env` takes effect immediately. *(the tokens)*
- **Env only** — no dashboard control; set it here or accept the default.
  *(paths, ports, timeouts, the vault key)*

---

## Safety & behavior

### `SAFETY_MODE`
The global lock. `read_only` (the default) refuses to run any task that is
`write` mode or declares a write capability, and hands the agent only read
tools. `read_write` lifts that gate. *Today it's effectively read-only either
way — no write capabilities are implemented — so `read_write` is a seam for a
future feature. Leave it `read_only`.* See [SECURITY.md](SECURITY.md).
- **Default:** `read_only`
- **Override:** Seed → Settings › Safety mode

### `SELF_EDITS_ENABLED`
Global master switch for prompt self-improvement (a task proposing a better
version of its own prompt). Off unless set to `1`/`true`/`yes`/`on`. Each task
also has its own toggle; both must be on.
- **Default:** off
- **Override:** Seed → Settings › Self-improvement

### `MAX_PROMPT_REWRITES_PER_DAY`
Default per-task daily cap on how many prompt proposals a task may make. A task
can override it individually. Set `0` to pause all proposing without disabling
the feature.
- **Default:** `3`
- **Override:** Seed → Settings › Self-improvement

---

## The reasoning brain (Claude)

### `CLAUDE_CODE_OAUTH_TOKEN`
Your Claude subscription token (`claude setup-token` → `sk-ant-oat01-…`). This is
what lets the agent think, on your flat subscription rather than metered API.
Without it the agent can't run.
- **Default:** none
- **Override:** Live fallback → Settings stores it in the encrypted vault

### `CLAUDE_MODEL`
Pin a specific model. Empty means Claude Code's own default.
- **Default:** empty (Claude Code default)
- **Override:** env only

### `CLAUDE_BIN`
Path to the Claude Code CLI binary.
- **Default:** `claude`
- **Override:** env only

### `AGENT_TIMEOUT_S`
Hard limit, in seconds, for one task run (total wall-clock — the agent subprocess and
its whole browser tree are killed when it's reached). Long browser work can take minutes.
This is the **global default**; a task may override it with its own **Time budget** field
(dashboard → task form) when its honest work runs longer — see [TASKS.md](TASKS.md).
- **Default:** `900`
- **Override:** env, or per task (`agent_timeout_s`, which wins when set)

### `SUGGEST_TIMEOUT_S`
Timeout for the prompt coach (the "✨ Ask Claude to improve this" call).
- **Default:** `120`
- **Override:** env only

### `MCP_CONFIG`
Path to the tool config that gives the agent its browser (see `.mcp.json`).
- **Default:** `.mcp.json`
- **Override:** env only

---

## Observability (OpenTelemetry)

Optional and **off by default** — telemetry is a complete no-op unless
`UNDERSTUDY_OTEL_ENDPOINT` is set (and if the OTel libraries aren't installed, it stays a
no-op), so it can never affect a run. When enabled, Understudy exports **one span per run**
(structural metadata only — task, status, duration, cost, tokens; never prompt/JD/résumé
content) and turns on **Claude Code's own telemetry** so the agent's timestamped event
trail is captured — the last event before a stall pinpoints a hung run. Pair it with the
`../monitoring` stack (OTel Collector → Tempo → Grafana), which redacts as a second line of
defense.

### `UNDERSTUDY_OTEL_ENDPOINT`
The collector's **OTLP-HTTP** endpoint. Must be HTTP (`:4318`), **not gRPC** — Claude Code's
Node exporter needs HTTP.
- **Default:** empty (telemetry off)
- **Example:** `http://otel-collector:4318`
- **Override:** env only

### `UNDERSTUDY_OTEL_SERVICE`
`service.name` stamped on the exported spans/events.
- **Default:** `understudy`
- **Override:** env only

---

## Slack notifications

### `SLACK_BOT_TOKEN`
Bot token (`xoxb-…`, `chat:write`) used to send you findings and re-login alerts.
Without a token + channel, notifications are skipped (everything else still runs).
- **Default:** none
- **Override:** Live fallback → Settings stores it in the vault

### `SLACK_APP_TOKEN`
App-level token (`xapp-…`, scope `connections:write`). Enables **interactive
buttons** via Socket Mode: when set, a self-proposed prompt change arrives with
**Accept**/**Decline** buttons you can click in Slack. Without it, that message is
plain text and you accept/decline in the dashboard instead. Requires Socket Mode
+ Interactivity enabled on the Slack app (see [SETUP.md](SETUP.md)).
- **Default:** none (buttons off; dashboard still works)
- **Override:** Live fallback → Settings stores it in the vault

### `SLACK_CHANNEL`
The channel id to post to (e.g. `C0XXXXXXX`). The bot must be a member of it.
- **Default:** none
- **Override:** Seed → Settings › Slack

*(The Slack on/off toggle is dashboard-only — Settings › Slack — and defaults on.)*

---

## Email-to-self (second notify channel)

A notification channel locked to **your own address** — read-only-safe like Slack
(it emails *you*, never a third party). Gmail SMTP with an app password kept in
the vault. All of these are also editable in **Settings › Email-to-self**.

### `EMAIL_ENABLED` / `EMAIL_TO`
Turn the channel on, and the single destination address (yours). `EMAIL_TO` is the
only recipient — the agent can never aim it elsewhere.
- **Defaults:** off / none
- **Override:** Seed → Settings

### `EMAIL_SMTP_HOST` / `EMAIL_SMTP_PORT` / `EMAIL_SMTP_USER` / `EMAIL_FROM`
SMTP transport. Defaults suit Gmail (`smtp.gmail.com:587`, STARTTLS). `EMAIL_SMTP_USER`
is your Gmail address; the **app password** is stored in the vault (Settings), not
here. `EMAIL_FROM` defaults to the SMTP user.
- **Defaults:** `smtp.gmail.com` / `587` / none / (SMTP user)
- **Override:** Seed → Settings; app password → Settings (vault)

---

## The vault key

### `UNDERSTUDY_SECRET_KEY`
The master key that decrypts every secret in the vault (site logins, tokens, SSH
keys). Strongest option: keep it here, off the data volume. If unset, a key is
generated on first run and stored at `UNDERSTUDY_SECRET_KEY_FILE`. **Lose this and
the encrypted secrets are unrecoverable; keep it safe.**
- **Default:** none (a key file is generated instead)
- **Override:** env only

### `UNDERSTUDY_SECRET_KEY_FILE`
Where the auto-generated key is written when `UNDERSTUDY_SECRET_KEY` isn't set.
Created `0600`.
- **Default:** `data/.secret.key`
- **Override:** env only

---

## Dashboard & network

### `WEB_HOST`
Address the dashboard binds to. In Docker it's `0.0.0.0` inside the container so a
reverse proxy on the same network can reach it by service name. Keep the container
port **unpublished** in the cloud (let the proxy reach it internally); locally you
publish `127.0.0.1:8765` to hit it directly. See the security section above for
the proxy model. There's also an unauthenticated **`/healthz`** endpoint (returns
`200 ok`) for proxy/load-balancer health checks.
- **Default:** `127.0.0.1`
- **Override:** env only

### `WEB_PORT`
Dashboard port.
- **Default:** `8765`
- **Override:** env only

---

## Reverse proxy & web security

Turn these on when an HTTPS reverse proxy (Traefik/nginx/Caddy, optionally behind
Cloudflare) sits in front of the app instead of an SSH tunnel. Behind a proxy the
**dashboard password becomes the only application lock**, so these settings add
the protections that model needs.

### `UNDERSTUDY_BEHIND_PROXY`
The master switch. When `true` it: trusts the proxy's `X-Forwarded-Proto/Host/For`
headers (so Flask knows it's on HTTPS and sees the real client IP), defaults
secure cookies **on**, and makes rate-limiting + logging key on the real client
IP. Leave it `false` for local `http://localhost` testing.
- **Default:** `false`
- **Override:** env only

### `UNDERSTUDY_PROXY_HOPS`
How many proxy hops to trust for `X-Forwarded-*`. **This is a security setting, not
cosmetic:** trusting too many hops lets a client forge the header and spoof its IP
to bypass rate limits. Set it to the number of proxies between the client and the
app — **Traefik only = `1`**, **Cloudflare → Traefik = `2`**. Only meaningful when
`UNDERSTUDY_BEHIND_PROXY=true`, and only safe because the app port isn't publicly
reachable (only your proxy can talk to it).
- **Default:** `1`
- **Override:** env only

### `SESSION_COOKIE_SECURE`
Explicit override for the login cookie's `Secure` flag. Unset = follow
`UNDERSTUDY_BEHIND_PROXY`.

> ⚠️ **Read this before you set it.** A `Secure` cookie is **only sent over
> HTTPS**. If you turn it on while reaching the dashboard over plain
> `http://` (e.g. local Docker testing on `http://localhost:8765`), your browser
> will silently refuse to send the session cookie — so **login will appear to do
> nothing and you can never stay signed in**. The rule:
> - **Local http testing** → leave `UNDERSTUDY_BEHIND_PROXY=false` (or set
>   `SESSION_COOKIE_SECURE=false`). Cookie is not Secure; login works over http.
> - **Behind an HTTPS proxy** → `UNDERSTUDY_BEHIND_PROXY=true` (or
>   `SESSION_COOKIE_SECURE=true`). The browser only ever talks HTTPS to the proxy,
>   so the Secure cookie flows fine, and it's protected in transit.
>
> You normally never touch this directly — just set `UNDERSTUDY_BEHIND_PROXY` and
> the cookie follows it. Use this only to force one behavior independently.
- **Default:** unset (follows `UNDERSTUDY_BEHIND_PROXY`)
- **Override:** env only

### `CSRF_ENABLED`
Require a per-session CSRF token on every state-changing POST. Leave it on;
turning it off removes a protection.
- **Default:** `true`
- **Override:** env only

### `RATE_LIMIT_ENABLED`
Master switch for login lockout + the global POST cap below.
- **Default:** `true`
- **Override:** env only

### `LOGIN_MAX_ATTEMPTS` / `LOGIN_WINDOW_S` / `LOGIN_LOCKOUT_S`
Brute-force lockout on the login page: after `LOGIN_MAX_ATTEMPTS` failed logins
from one IP within `LOGIN_WINDOW_S` seconds, that IP is locked out for
`LOGIN_LOCKOUT_S` seconds (even a correct password is refused while locked).
- **Defaults:** `10` attempts / `300`s window / `900`s lockout
- **Override:** env only

### `POST_MAX_PER_WINDOW` / `POST_WINDOW_S`
A coarse per-IP cap on POSTs, to blunt scripted abuse: at most
`POST_MAX_PER_WINDOW` POSTs per `POST_WINDOW_S` seconds. Set `POST_MAX_PER_WINDOW`
to `0` to disable.
- **Defaults:** `240` per `60`s
- **Override:** env only

---

## Storage & housekeeping

### `UNDERSTUDY_DATA_DIR`
Base data directory: the SQLite database, the browser profile (your logins), and
the generated vault key. This is your durable, backup-able state.
- **Default:** `data`
- **Override:** env only

### `UNDERSTUDY_DB`
Path to the SQLite database file.
- **Default:** `<data dir>/understudy.db`
- **Override:** env only

### `UNDERSTUDY_PROFILE_DIR`
The persistent Chromium profile the agent reuses across runs and that you seed
via noVNC. Keeping one profile is what makes logins last.
- **Default:** `<data dir>/browser-profile`
- **Override:** env only

### `UNDERSTUDY_TASKS_DIR`
Per-task working folders (deliverable files, and space for a task's own memory).
Under the data volume, so it's backed up with everything else.
- **Default:** `<data dir>/tasks`
- **Override:** env only

### `UNDERSTUDY_LOGS_DIR`
Where rotating logs are written.
- **Default:** `logs`
- **Override:** env only

### `UNDERSTUDY_SCRIPTS_DIR`
Where `login.sh` (the noVNC helper) lives; used by the Authenticate button.
- **Default:** `scripts`
- **Override:** env only

### `UNDERSTUDY_RUN_LOCK`
Path to the cross-process run lock. Only one agent run may drive the shared
browser at a time; this `flock` file enforces it across the scheduler and the
dashboard. It **must sit on a filesystem where `flock` works** — *not* a
bind-mounted volume (flock is silently a no-op on some Docker/virtiofs mounts, in
which case runs could collide). In Docker it's pointed at `/tmp` for that reason;
locally the default under `data/` is fine. It never needs to persist.
- **Default:** `<data dir>/run.lock` (Docker sets `/tmp/understudy-run.lock`)
- **Override:** env only

### `TZ`
Timezone for cron schedules and log timestamps.
- **Default:** `America/New_York`
- **Override:** env only

### `SCHEDULER_RELOAD_S`
How often (seconds) the scheduler re-syncs its jobs to the database, so a task you
add/edit/delete in the dashboard starts (or stops) firing without restarting the
scheduler. Minimum 15s.
- **Default:** `60`
- **Override:** env only

### `LOG_LEVEL`
Log verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`).
- **Default:** `INFO`
- **Override:** env only

---

## Quick rules of thumb

- **Want to change a mode or toggle after first boot?** Use the dashboard —
  `.env` is ignored for those once the database has a value.
- **Want to rotate a token?** Set it in Settings (vault), or edit `.env` if the
  vault doesn't hold one.
- **Back up your state?** Copy the `data/` directory — it's the whole app: tasks,
  runs, encrypted secrets, and (unless you set `UNDERSTUDY_SECRET_KEY`) the key.
  For real safety, set `UNDERSTUDY_SECRET_KEY` yourself and store it separately.

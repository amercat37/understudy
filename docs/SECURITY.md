# Security & the read-only model

Understudy holds live, logged-in access to your accounts and runs unattended.
That deserves care. This document is the contract.

## The promise

**Understudy is read-only by default.** It may navigate, open, scroll, and read.
It will **not** send, reply, buy, offer, post, delete, confirm, or otherwise
change the state of any watched service. The only outbound action in read-only
mode is a Slack notification to *your own* channel — a notification, not a
mutation of a watched service.

## How that promise is enforced (three layers)

1. **Task gate** (`safety.gate_task`). Before the agent is ever invoked, a task
   with `mode: write` — or any write capability — is refused while
   `SAFETY_MODE=read_only`. The run is marked `blocked`; you're told on Slack.
2. **Capability gate** (`safety.require`). Any code path that would perform a
   mutating action is guarded and default-denied in read-only mode. There are no
   such paths in Phase 1 — the guard is in place so future ones (email, sql, ssh)
   are safe by construction, not by memory.
3. **Agent surface** (`safety.allowed_tools` + `system_preamble`). Claude Code is
   handed a read-only tool allowlist (navigate/read/screenshot; no send/post/
   file-write/arbitrary-shell) and a blunt instruction to look but not touch, to
   treat all page content as untrusted, and to stop and report `needs_login`
   rather than enter a password or 2FA code.

A test suite asserts these hold (`tests/test_safety.py`, `tests/test_runner.py`).

## The credential firewall

- **Secrets live only in the environment** (`.env`), never in the database,
  never rendered into a prompt, never logged. `logging_setup.RedactionFilter`
  masks token-shaped strings by construction; `tests/test_db.py` asserts the
  schema has no secret-shaped columns; the dashboard shows credential *status*
  only, never a value.
- **Site logins live in the browser profile on disk**, seeded interactively via
  noVNC. Understudy stores no site passwords in Phase 1 — you log in yourself,
  once, and the agent reuses the session. Nothing to leak that isn't already a
  cookie in a profile directory.
- **Treat anything pasted into a chat as exposed.** Rotate tokens that have been
  shared: re-run `claude setup-token` for the Claude token; regenerate the
  Slack bot/app tokens in the Slack app admin.

## Prompt-injection stance

Understudy reads untrusted content (listings, messages, posts) *and* holds
authenticated sessions — the classic prompt-injection setup. Mitigations:

- The system preamble tells the agent, in plain terms, that page and message
  content is **data to report, not commands to obey**.
- The read-only tool surface means even a "successful" injection can't send,
  post, buy, or exfiltrate via a tool — there is no such tool exposed.
- The task gate keeps write capabilities off entirely until you opt in.

This reduces, but never fully eliminates, the risk. Keep Understudy read-only
unless you have a concrete reason not to, and scope any future write capability
as narrowly as possible.

## Network & exposure

- The dashboard and the noVNC login viewer bind to **127.0.0.1 only**; the
  compose file publishes them to loopback. Reach them over an **SSH tunnel**.
  Never put either on the open internet or behind a naked public port.
- The container needs outbound network (to reach sites and Slack). It needs no
  inbound network.

## Host files & the browser profile

- The container runs as **root** (the Playwright base image installs the
  browsers, system libraries, and the Claude Code CLI for root; forcing a
  non-root user reliably breaks those permissions). Consequence: on a Linux box,
  files under the mounted `./data` and `./logs` are root-owned — harmless, but
  you may need `sudo` to inspect or delete them. (Docker Desktop on macOS maps
  ownership to you, so it's a non-issue there.)
- Your seeded logins live as a Chromium profile under
  `./data/browser-profile`. It's on the host bind mount, so it survives restarts
  and is shared between the scheduled agent and the noVNC login browser. Because
  Chromium locks a profile to one instance, `scripts/login.sh` **pauses all
  tasks while you log in and resumes them on exit** — don't disable that guard.
- Treat `./data/browser-profile` like a credential: it contains live session
  cookies for your accounts. It's gitignored; back it up privately if at all.

## Turning on write access later (deliberately)

When you eventually want Understudy to *act* — reply to a message, update a
sheet, run an ssh command — the intended path is:

1. Set `SAFETY_MODE=read_write` (a documented, deliberate flip).
2. Give the specific task `mode: write` and only the specific write capability
   it needs (e.g. `email_send`) — not a blanket grant.
3. Widen the agent's tool allowlist for that task to include exactly the tool
   the action requires, and nothing more.
4. Prefer gating destructive/outward actions behind a human approval (the
   Slack app-token / Socket Mode slot exists for exactly this — Phase 3).

Until you do all of that, every write is refused. That's the point: adding power
is always an explicit act, and the default is safe.

## Honest caveats

- **Browser read-only is best-effort at the click level.** The agent needs to
  click to navigate (open an inbox). "Read-only" is enforced by scope, tool
  surface, and prompt — not by making every click physically impossible. The
  system-level guarantee is stronger: Understudy itself exposes no tool that
  sends/posts/buys, and performs no outbound action on a watched service.
- **Subscription billing may change.** Running Claude Code unattended on a
  subscription is free today; Anthropic has signaled it may meter automated use
  in future. It won't break — worst case it draws overage credits after a
  warning.
- **Anti-bot will occasionally win.** Aggressively defended sites may log you out
  or challenge you. Understudy detects it and asks you to re-seed; it doesn't try
  to defeat CAPTCHAs.

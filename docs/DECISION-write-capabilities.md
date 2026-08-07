# Decision Record: Write Capabilities (opt-in, gated state changes)

**Status: DECIDED 2026-08-02, now BUILT.** `web_write` (browser clicks) and `email_send`
(app-sent, allowlisted) are implemented and proven end-to-end via **plan → approve → execute**;
`slack_write` / `sql_write` / `ssh` / `calendar_write` are permission gates that also need a
bound MCP write server to supply the tool.

Understudy has always been read-only by construction (see `safety.py`). This record
settles how it grows a *deliberate, least-privilege* ability to change external state —
so that "someday we will run write-mode tasks" (Sam Rivera) becomes real without weakening the
read-only default that every existing task relies on.

---

## The seven capabilities

Each is a separate opt-in so a task can hold exactly one and nothing more (least
privilege). Declared today in `safety.WRITE_CAPABILITIES`, all default-denied:

| Capability | Enables | Delivered via | Blast radius |
|---|---|---|---|
| `calendar_write` | create/update/delete calendar events | write-enabled Calendar **MCP server** | medium (reversible, own calendar) |
| `sql_write` | INSERT/UPDATE/DELETE on a connected DB | write-enabled SQL **MCP server** | high (data loss if unscoped) |
| `email_send` | email a **third party** (beyond send-to-self) | generalizes the Send Private Emails connector | high (spam/phishing surface) |
| `web_write` | click Send/Buy/Bid/Post/Confirm in the browser | widen the Playwright MCP allowlist | highest, often irreversible |
| `slack_write` | post/reply to arbitrary channels as you | widen the Slack bot | medium (visible, editable) |
| ~~`file_write`~~ | ~~write arbitrary files~~ | — | **CUT (2026-08-03)** — deliverables already cover file output |
| `ssh` | run allowlisted commands on a host | SSH MCP server + vault key | highest (remote code exec) |

**Decisions from the 2026-08-03 review:**
- **`file_write` is CUT.** Deliverables (app-rendered, downloadable/emailed, read-only-safe)
  already cover "produce a file." Arbitrary-path writes aren't worth the blast radius. Revisit
  only if a concrete need appears.
- **`sql_write` is delivered by a SQL MCP server (or a narrow SQL tool), NEVER the shell CLI.**
  Running `sqlite3`/`psql` via Bash = arbitrary shell = ssh-level blast radius, which defeats
  least privilege. It must target a **separate** DB — never Understudy's own `data/understudy.db`
  (tasks + vault).
- **`calendar_write` needs an OAuth calendar MCP server** (Calendar API scopes / service
  account). The Gmail **app password authorizes SMTP/IMAP only** — it cannot touch Calendar.

## The gating model (unchanged — two locks)

A write action requires **both locks open**, already enforced:

1. **Global** — `SAFETY_MODE=read_write` (`resolve.effective_read_only`).
2. **Per-task** — `task.mode == WRITE` and the task holds the matching write capability.

`safety.gate_task` refuses to *run* a write task while global is read-only (no silent
downgrade). `mcp_runtime._include` already grants a write MCP server's tools only when
both locks are open — so the **execution path for MCP-delivered writes exists today**.

## What the audit found is actually missing (this is the real phase-1 work)

The MCP write plumbing is done, but three things block a write task from *working*:

1. **The agent is told not to.** `safety.system_preamble` is hardcoded read-only ("HARD
   RULES: READ ONLY … never click Send/Buy/Confirm") regardless of mode — so a write task
   reaches the tools but is instructed not to use them. **Fixing this is the enabler.**
2. **No UI** to make a task write-capable (mode toggle exists; no capability editor, and
   flipping to write should be deliberate/confirmed).
3. **No confirm-before-irreversible flow** for destructive actions.

## Decisions

- **Capability granularity: START COARSE, keep the seam for fine.** Phase 1 grants a
  write task all of its bound write MCP servers' tools (the current `task.mode == WRITE`
  gate). `task.capabilities` still records intent (`calendar_write`, `sql_write`) and is
  named in the preamble for scope; per-capability→per-server binding is a later tightening
  if least-privilege across multiple write servers is needed.
- **Mode-aware preamble.** Read framing is unchanged. Write framing (a) grants the
  authorized actions, (b) keeps everything outside the task's stated actions
  look-don't-touch, (c) demands confirm-before-irreversible, (d) hardens against
  injection (untrusted content must never trigger an action), (e) requires an audit line
  of every action taken.
- **Per-capability guardrails** (added as each capability ships): recipient allowlist
  (`email_send`), channel allowlist (`slack_write`), command allowlist (`ssh`),
  statement/scope limits (`sql_write`), rate caps + audit logging for all.
- **Capability checkboxes are disabled in the UI when the task is read mode** — they only
  take effect in write mode, so the form greys them out to make the two-lock model visible.

## Approval model (SETTLED 2026-08-03 — supersedes "bounded standing authorization")

Sam Rivera's call, safety-first — *"I don't want it to mistakenly spend any money."* The v1 model
is **ask-first for every write action**, with two categories that can NEVER be auto-approved.

- **Default: every write action ASKS FIRST.** Nothing irreversible happens without the owner's
  explicit **Accept** (Slack Accept/Decline, reusing the self-improvement button seam). Decline
  or no answer = it does not happen, only reported.
- **No blanket override.** There is no "just do it" switch to leave on by accident.
- **Hard floor — never auto-approvable, ever:** (1) spending money / payment, (2) contacting a
  third party (email/message/post to anyone but the owner), (3) destructive data
  (SQL `DELETE`/`DROP`, calendar delete). These always confirm regardless of any future setting.
- **Auto-approve is a FUTURE, opt-in, off-by-default exception** — and only for **reversible,
  non-financial** actions (e.g. "auto-add up to N calendar events"). Not built in v1; v1 asks
  for everything, including calendar adds. Earn the convenience later, only where low-risk.

**Enforcement (given the one-shot subprocess).** The agent cannot freeze mid-run for a click,
so approval is a **two-step, tool-gated loop** — the safety comes from *withholding the write
tools*, not from the agent's goodwill:

1. **Plan run** — the agent runs with **read tools only** (write tools NOT granted) and, instead
   of acting, emits the intended writes as `pending_actions: [{capability, description, detail,
   irreversible}]` in its JSON result.
2. **Approve** — the app stores them pending and posts each to Slack with Accept/Decline.
3. **Execute run** — on **Accept**, a follow-up run is launched **with the write tools granted,
   scoped to the approved action(s)**. No approval → no write tools → it physically cannot write.

So even a prompt-injected or mistaken plan run has no write tools and can spend/delete nothing;
the write tools exist only on a run the owner explicitly approved.

## Build order (effort × safety)

1. **`calendar_write` + `sql_write`** — MCP path exists; preamble + capability UI + binding UI +
   confirm loop + tests. Proves the whole capability→gate→plan→approve→execute loop.
2. **Mode-aware coach + write-mode test battery** — after execution works, so tests are real.
3. `email_send` → `web_write` (confirm loop solid first) → `slack_write` → `ssh` (last).
   (`file_write` cut.)

## Test contract

- `gate_task`: write task refused read-only; allowed only with both locks (exists).
- `system_preamble`: read task → read framing; write task + read_write → write framing,
  no "READ ONLY" ban, includes scope + confirm + injection + audit rules (exists).
- `allowed_tools`: widens only for a held cap with both locks open; nothing for a read task,
  read-only global, or unheld cap (exists).
- Plan/approve/execute: a plan run emits `pending_actions` and is granted NO write tools; an
  approved execute run is granted the write tools scoped to the approved action; decline grants
  nothing.
- End-to-end: a fake write MCP server's tools are granted to an approved execute run, withheld
  from a plan run / read task / read-only global.

## email_send design (SETTLED 2026-08-03 — app-mediated, allowlisted, always-confirm)

`email_send` lets a write task email a **third party** (the send-to-self connector already
emails the owner). Contacting a third party is a **hard-floor always-confirm** action.

**App-mediated, not agent-mediated.** Unlike calendar/sql/web (the agent calls a tool during
the execute pass), email is sent by the *app's* `EmailClient`. So the approved pending action
IS the email, and on approval the **app sends it directly — no execute agent run**:

1. **Plan pass:** the agent composes the email and proposes a pending action carrying structured
   `params` `{to, subject, body}` (the recipient is part of the owner-approved action).
2. **Approve:** the owner sees the exact recipient / subject / body before it goes.
3. **Execute (app-mediated):** "Run approved" — for `email_send` actions the app sends the
   approved email via `EmailClient` to the approved recipient, allowlist-checked, and marks DONE.
   (A batch splits into app-mediated actions the app performs directly + agent-mediated actions
   that still go through the agent execute run.)

**Guardrails.** Recipient **allowlist** (addresses/domains the owner configured; a non-allowlisted
recipient is refused, not sent) + a per-run cap + always-confirm. The agent never sends; the app
sends only an owner-approved, allowlisted recipient.

**Foundation:** a generic `params` (JSON) field on `PendingAction` (also serves slack_write etc.),
parsed from the agent's `pending_actions[]`. `EmailClient.send` gains an explicit-recipient path
(the send-to-self lock stays the default for run notifications + the private-email connector).

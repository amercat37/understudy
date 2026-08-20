# Writing tasks

Everything Understudy does is a task, and you manage tasks entirely from the
**Tasks** tab in the dashboard — add, edit, delete, pause/resume, and **Run now**.
The database (a single file in `./data`) is the one source of truth; there is no
config file to edit.

## Anatomy of a task

When you click **+ New task** you fill in:

| Field | What it is |
|---|---|
| **Name** | Unique id; also the scheduler job id. Can't change after creation. |
| **Site label** | Human label for the target (e.g. `ebay`); drives session-health tracking. |
| **Schedule** | 5-field cron (`min hour day month weekday`). |
| **Time budget** | Seconds the agent may run before it's stopped. Blank = the global `AGENT_TIMEOUT_S` default (900s). Raise it (up to 7200) for heavy tasks that legitimately need longer — e.g. a job hunt that runs many searches and opens each listing; if such a run is killed at the default, it delivers nothing. |
| **Safety mode** | `read` (default) or `write` — write tasks are gated (see below). |
| **Prompt** | What you want done — it runs read-only and reports; it doesn't act. |

On the form, **✨ Ask Claude to improve this** sends your draft prompt to Claude
and offers a tighter, read-only-friendly rewrite you can accept or decline.
Nothing is applied unless you accept it.

## Cron quick reference

| You want… | `schedule` |
|---|---|
| Every hour, on the hour | `0 * * * *` |
| Every 30 minutes | `*/30 * * * *` |
| 8am and 8pm daily | `0 8,20 * * *` |
| Weekdays at 9am | `0 9 * * mon-fri` |
| Once a day at 7:15am | `15 7 * * *` |

Times use the container's `TZ` (default `America/New_York`).

> ⚠️ **Use day *names* for weekday schedules.** APScheduler reads a **numeric**
> day-of-week as **0 = Monday** (not standard cron's 0 = Sunday), so `* * * * 1-5`
> is Tue–Sat and `* * * * 1,4` is Tue/Fri — a silent one-day shift. Write
> `mon-fri`, `mon,thu`, etc. instead; names resolve unambiguously.

## Writing a good prompt

Understudy runs your prompt read-only and expects a short JSON result at the end
(the system preamble in `safety.py` tells the agent exactly how). You don't write
the JSON — you write the task; the agent formats the result. Good prompts:

- **State the target and the goal plainly.** "Open my eBay inbox and list new
  messages" beats "check eBay".
- **Define 'new'.** Tell it what makes a finding unique so repeat runs stay quiet
  — usually an item id or a URL. Understudy dedupes on the finding `key`.
- **Say what NOT to do** if it matters ("don't bid, don't contact sellers") —
  though the read-only gate already forbids state changes.
- **Give it an out.** "If you're logged out or hit a verification wall, report
  needs_login and stop." Understudy turns that into a Slack "re-login" ping.

## Modes and capabilities (the safety gate)

A task has a **mode** and a set of **capabilities**. The mode decides whether the
task may act at all; capabilities decide *what kind* of action — and, importantly,
where the **tool** to perform it comes from.

**Mode**

- `read` (default) — look, don't touch. Always allowed.
- `write` — allowed to act. **Refused while the global safety mode is read-only**
  (the default). Two locks: the global mode *and* the task's mode must both permit a
  write. A blocked write run is marked `blocked` and tells you why.

**Read-safe capabilities** — opt-in per task, available in *any* mode, never commit
anything (so they aren't greyed out in read mode):

- **Page interaction** (`web_interact`) — let the task click, type, pick dates, and
  open items *to reveal* data (e.g. a price hidden behind a button). It never clicks
  Buy/Send/Confirm. Off by default; tick it only when a task must interact to *read*.
- **Document sandbox** (`documents`) — produce and format-preservingly edit real
  documents in an air-gapped sandbox (no internet, no access to your data).

**Write capabilities** — only apply when the task is `write` *and* the global mode is
read/write (the checkboxes grey out in read mode). Granting one is always deliberate,
and irreversible actions (payment, delete, contacting a third party) always ask you
first via the **plan → approve → execute** flow. But a capability is only *permission*;
the agent still needs a **tool** to carry it out, and that comes from one of three
places:

| Capability | Where its tool comes from | Ready out of the box? |
|---|---|---|
| `web_write` | Built in — the browser click/type verbs, on an approved run | ✅ |
| `email_send` | The app sends it (your configured Gmail SMTP) | ✅ |
| `file_write` | Built in — Write/Edit within the workspace | ✅ |
| `slack_write` | A bound **Slack MCP server** | ⚠️ needs MCP |
| `calendar_write` | A bound **Calendar MCP server** | ⚠️ needs MCP |
| `sql_write` | A bound **database MCP server** | ⚠️ needs MCP |
| `ssh` | A bound **SSH MCP server** | ⚠️ needs MCP |

The last four are **gate-only**: the checkbox authorizes the *category*, but nothing
runs until you connect and bind an MCP server that provides the tool (add it on the
**MCP** tab, then bind it on the task). Grant one with no matching MCP bound and the
task form **warns you** — otherwise the action would pass planning and your approval,
then fail at execute time with "no tool".

**`web_write` vs `web_interact`.** `web_write` grants the browser click/type verbs but
only on a run you've **approved** (to commit Buy/Send). `web_interact` grants the same
verbs read-safely on **every** pass, but only to *reveal* data, never to commit. A
write task that must click around to work out *what* to propose during planning wants
both; one that only commits a known action needs just `web_write`.

See [SECURITY.md](SECURITY.md) and
[DECISION-write-capabilities.md](DECISION-write-capabilities.md).

## Per-task credentials (least privilege)

On a task's page, **Bound credentials** lists the secrets in your vault; tick only
the ones this task may use. A task can use nothing but what you've bound to it,
and the values are never shown, never logged, and never placed in the agent's
prompt — they're decrypted only at login time. Add credentials on the **Secrets**
tab first, then bind them here.

## Prompt history & self-improvement

Every prompt change records a new version (the "palimpsest") — visible on the
task page, newest first, with who changed it: `human` when you edit it, `self`
when a task proposes its own improvement. Nothing is ever overwritten.

Self-improvement is **opt-in and never silent**: off by default, enabled globally
(Settings) *and* per task, rate-limited per day, and every proposed change waits
for you to **accept or decline** it — the agent never rewrites its own prompt on
its own. See [SECURITY.md](SECURITY.md).

Proposals are meant to be **rare**. The agent's default every run is *not* to
propose. It should only suggest a change when something **external** shifts so the
current prompt can no longer do the job correctly — e.g. the page adds a new
place the item is sold and the task should now include it, or the thing you track
changes shape so the current instructions would miss or misreport it — or when it
finds a materially better way to reach the *same* goal. It must never propose to
reword, restyle, or "optimize" a prompt that is already working. The task's goal
stays fixed; only *how* it's achieved can adapt.

## Managing tasks by talking to Claude

Via the MCP control server (see SETUP/ARCHITECTURE): "list my Understudy tasks",
"pause the apple-watch task", "run ebay-messages now". These manage Understudy's
own task list; they never act on an external service.

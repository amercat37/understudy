# Setup

Everything you need to get Understudy running, start to finish. Budget ~20
minutes the first time.

- [1. Get the Claude subscription token](#1-get-the-claude-subscription-token)
- [2. Create the Slack bot](#2-create-the-slack-bot)
- [2.5 Email notifications (optional)](#25-email-notifications-optional)
- [3. Configure `.env`](#3-configure-env)
- [4. Deploy on your box](#4-deploy-on-your-box)
- [5. Seed a login (noVNC)](#5-seed-a-login-novnc)
- [6. Verify](#6-verify)

---

## 1. Get the Claude subscription token

Understudy's brain is the **Claude Code CLI** running on your **Pro/Max
subscription** — no metered API billing. To run it unattended in a container it
needs a long-lived token (the container is headless and can't do a browser
login itself). You generate that token once, on a machine with a browser.

On your laptop (which has Claude Code installed and a browser):

```bash
claude setup-token
```

- A browser opens; authorize against your Claude subscription.
- **The token prints in your terminal** — a long string starting `sk-ant-oat01-…`.
  (The browser just shows "you can now close this window"; the token is in the
  *terminal*, not the browser.)
- If it scrolls past, capture it to a file: `claude setup-token > token.txt`,
  then copy the `sk-ant-oat01-…` line.

That string is your `CLAUDE_CODE_OAUTH_TOKEN`. It lasts ~1 year; re-run
`claude setup-token` any time to mint a fresh one and invalidate the old.

> **Note:** requires a Pro or Max plan. `setup-token` is the only auth path that
> works headless *and* honors the subscription. Understudy deliberately avoids
> Claude Code's `--bare` mode, which ignores this token.

---

## 2. Create the Slack bot

You need a **bot token** (to post) and a **channel** (to post into). An
**app-level token** is only needed later for approval buttons (Phase 3) — skip
it for read-only Phase 1 if you like.

### 2a. Create the app

1. Go to **https://api.slack.com/apps** → **Create New App** → **From scratch**.
2. Name it `Understudy`, pick your workspace, **Create App**.

### 2b. Add bot scopes and install

1. Left sidebar → **OAuth & Permissions**.
2. Under **Scopes → Bot Token Scopes**, add:
   - `chat:write` — post messages (required)
   - `files:write` — attach screenshots (recommended)
   - `groups:read` — *optional*, only if you want to resolve a private channel by name
3. Scroll up → **Install to Workspace** → **Allow**.
4. Copy the **Bot User OAuth Token** (`xoxb-…`). That's `SLACK_BOT_TOKEN`.

### 2c. Make a channel and invite the bot

1. In Slack, create a channel (e.g. private `#understudy`).
2. **Invite the bot:** in that channel, type `/invite @Understudy`.
   *Private channels gate on membership — no scope lets a bot post to a private
   channel it isn't a member of.*
3. Get the **channel ID**: click the channel name → **About** → scroll down →
   copy the ID (`C0…`). That's `SLACK_CHANNEL`.

### 2d. (Optional) App token for interactive buttons

Do this if you want to **Accept/Decline a self-proposed prompt change right from
the Slack message** instead of the dashboard. It uses Socket Mode — Slack
connects out to you, so there's no public URL. Three toggles on the app:

1. Left sidebar → **Socket Mode** → **Enable Socket Mode** → on.
2. When prompted, generate an **app-level token** — name it `understudy-socket`,
   it auto-adds the `connections:write` scope → **Generate**. Copy the `xapp-…`
   token; that's `SLACK_APP_TOKEN`. (Also under **Basic Information → App-Level
   Tokens**.)
3. Left sidebar → **Interactivity & Shortcuts** → toggle **Interactivity** on.
   (With Socket Mode, no Request URL is needed — leave it blank.)
4. **Reinstall** the app to your workspace to apply the changes
   (**OAuth & Permissions → Reinstall**).

Then paste the `xapp-…` token into the dashboard (**Settings → System tokens**),
or set `SLACK_APP_TOKEN` in `.env`. Understudy starts the listener automatically
when the token is present; without it, proposals arrive as plain text and you
accept/decline in the dashboard. Only *you* (channel members) see the buttons.

### Token cheat-sheet

| Token | Where | Starts with | Scopes / setting |
|---|---|---|---|
| Bot token | OAuth & Permissions → Install | `xoxb-…` | `chat:write`, `files:write` |
| App-level token *(interactive buttons)* | Basic Information → App-Level Tokens | `xapp-…` | `connections:write` + Socket Mode + Interactivity |
| Channel ID | Channel → About | `C0…` | invite the bot first |

---

## 2.5 Email notifications (optional)

A second notify channel alongside Slack, using **Gmail SMTP**. It is **locked to your
own address** — read-only-safe like Slack: it only ever emails *you*, never a third
party, and the agent never controls the destination.

**Set it up** in the dashboard under **Settings → Email**:

1. Create a [Google app password](https://myaccount.google.com/apppasswords) (requires
   2-Step Verification on your Google account).
2. Check **Send email notifications** and fill in:
   - **Send to (your address):** e.g. `you@gmail.com`
   - **Gmail address (SMTP user):** the same address
   - **SMTP host:** `smtp.gmail.com` · **Port:** `587`
   - **App password:** paste it (stored encrypted in the vault).

**When it fires** — exactly like Slack, and *quiet by design*: you get an email when a
job reports **changes**, produces a **deliverable**, or hits a **status warning**
(needs-login / couldn't-check / error / blocked). A no-change run stays silent.

### Per-job control (independent of the global switch)

The **Send email notifications** checkbox is the default for *all* jobs. Each job can
override it on its add/edit form under **Email for this job**:

| Setting | Behavior |
|---|---|
| **Follow the global email setting** *(default)* | Emails only when the global switch is on. |
| **Always email this job** | Emails **even when the global switch is off** (SMTP must still be configured). Use this to leave email off globally but have one job email you. |
| **Never email this job** | Stays silent even when the global switch is on. |

Run **notifications** (the "Email for this job" setting above) always go to your plain
base address — a simple "here's what happened" ping, just like Slack. They are never
tagged.

### "Send Private Emails" connector — the agent *delivers* to you

The setting above is the app **notifying** you on a diff. This is different: a job where
the **agent itself composes and delivers** documents it produced. Turn on **Send Private
Emails connector** on the task's form, then write the intent in the prompt:

> *"Find the best 5 roles on Indeed matching my skills, tailor my resume and cover letter
> to each, and email them to me — one email per role with the job description in the body —
> so I can review and apply myself."*

The agent produces the emails (subject, body, attachments); the **app** sends them.

**Gmail plus-addressing (`+tag`) for deliveries.** The connector has an optional
**Private email tag**. With a base address of `you@gmail.com`, a task tagged `jobs`
delivers to **`you+jobs@gmail.com`** — same inbox, but you can filter/label it in Gmail.
The tag is sanitized to local-part characters, is *always* a `+`-variant of your one
configured address, and is set by **you** on the task, never by the agent. Blank = your
plain address.

Safety is by construction:

- **Locked to your own address.** The recipient is always your base address or *your*
  `+tag` variant — the agent supplies only the document content, never a recipient or a
  tag, so it can't email anyone else. Same read-only-safe guarantee as the notification
  channel.
- **The agent never holds your app password** — the app does the sending.
- **Capped per run** (10) so a bad page or a loop can't spam even your own inbox.
- Works even if the global email checkbox is off (it just needs email *configured*).
- Every attachment is also **saved as a deliverable**, downloadable from the task page.

This is *not* a general "email anyone" tool — that would be a write action and is
deliberately not built. Sending to a third party stays behind read/write mode + a future
approval/allowlist layer.

### Testing your credentials

Settings has a **Test** button next to the email app password and each system token
(Claude, Slack bot, Slack app). They verify a credential *works* — SMTP login, Slack
`auth.test`, a tiny Claude call — without sending or posting anything. Save first, then
Test.

---

## 3. Configure `.env`

```bash
cp .env.example .env
```

Fill in:

```ini
SAFETY_MODE=read_only
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-…     # from step 1
SLACK_BOT_TOKEN=xoxb-…                       # from step 2b
SLACK_CHANNEL=C0…                            # from step 2c
# SLACK_APP_TOKEN=xapp-…                      # only if you did step 2d
TZ=America/Los_Angeles
```

`.env` is gitignored. Treat every token as sensitive; rotate any that has been
pasted into a chat or shared. See [SECURITY.md](SECURITY.md).

---

## 4. Deploy on your box

On your always-on Linux box (Docker + Docker Compose installed):

```bash
git clone <your-repo> understudy && cd understudy   # or rsync the folder
cp .env.example .env    # then edit as in step 3
docker compose up -d --build
docker compose logs -f understudy
```

The container runs `understudy doctor`, then starts the dashboard
(`127.0.0.1:8765`) and the scheduler. On first visit the dashboard walks you
through setting a password and (optionally) pasting your tokens — no files to
edit.

**Reach it only over SSH** — nothing is exposed to the internet:

```bash
ssh -L 8765:127.0.0.1:8765 -L 6080:127.0.0.1:6080 you@your-box
# then on your Mac: open http://127.0.0.1:8765
```

---

## 5. Seed a login (noVNC)

The scheduled agent is headless and can't clear a login form or a 2FA prompt.
Seed each site's session **once**, interactively, into the browser profile the
agent reuses. Because you log in on the box's own browser and IP, the session
lasts far longer than one copied from another machine.

With the tunnel from step 4 open:

```bash
docker compose exec understudy /app/scripts/login.sh https://www.ebay.com
```

Then on your Mac, open **http://127.0.0.1:6080/vnc.html**. You'll see the live
browser. Log in, type your 2FA code, land on your inbox, then press **Ctrl-C**
in the `login.sh` terminal to close it. The session is now saved in the profile;
the scheduled agent will reuse it.

Repeat for each site (OfferUp, Nextdoor, …). When a site eventually logs you
out, Understudy flags it on the dashboard and pings Slack — just re-run this.

---

## 5.5 Track values over time (optional)

For a watch, the task form has a **"Track fields over time"** box — a comma-separated
list of attribute names, e.g. `price`. When set, every run records a new data point for
that field **only when its value changes**, and the task page shows the history. This is
how you get "has this drifted over 30 days" without it being locked in prose.

- It's **opt-in and consequence-free**: it changes nothing about what gets reported to
  you — it only keeps a queryable record for later. Leave it blank for tasks that just
  summarize or produce documents.
- A run that couldn't observe (`could_not_check` / login wall / error) records **nothing**,
  so a failed page load can never write a false value — it just leaves a gap.
- The agent is told to report the named fields each run, so keep the names simple and
  stable (a bare `price`, not `current price ($)`).

## 6. Verify

```bash
# Config looks right?
docker compose exec understudy understudy doctor

# Run the no-login task once and watch it end-to-end:
docker compose exec understudy understudy run apple-watch-deal

# Then the logged-in one (after seeding the eBay session):
docker compose exec understudy understudy run ebay-messages
```

You should see a run appear on the dashboard with a full transcript, and — if
there's anything new — a message in `#understudy`. If a run ends `needs_login`,
go back to step 5.

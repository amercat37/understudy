# Phase 2 — sandbox / isolation design

Phase 1 (done) runs the agent **non-root** and locks the vault key + DB to root. Phase 2 —
cookie sealing (the browser runs as a separate uid so the agent can't read the login profile)
and an air-gapped, no-egress compute sandbox — is **now built and verified live**. This
document is the design record for it.

## 0. FEASIBILITY — verified empirically 2026-08-05 (this decided the design)

The choice between "one container + namespaces" (A) and "separate containers" (B) is **not**
a preference — it was settled by what the platform actually permits:

- **In-container jailing FAILS.** In the running container, `unshare -n`, `bwrap`, and user
  namespaces all return `Operation not permitted` — no `CAP_SYS_ADMIN` (only `cap_net_raw`).
  Making them work needs `--privileged`/loosened seccomp = a bigger hole than we're closing.
  ⇒ **Option A's no-network compute jail is infeasible without weakening the container.**
- **Docker internal networks WORK.** A container on a `--internal` network cannot reach the
  internet (verified: `URLError`) with zero added privileges. ⇒ the clean no-network jail is a
  **separate container**, not in-container namespaces.
- **Doc tools already ship in the image** — `python-docx`, `openpyxl`, `Pillow`, `fpdf2`,
  `python-pptx` all import offline (render.py deps), plus headless **LibreOffice Writer**
  (offline `docx`→`pdf` render + page counting; see [DESIGN-inplace-documents](DESIGN-inplace-documents.md)).
  `pandoc` is absent (optional).

**Verdict: the compute jail must be a separate container (Option B).** We adopt B, but
**additively** — the proven app+agent+browser path is untouched; we ADD a `compute` sidecar on
an internal network. This protects functionality (#1) while delivering the isolation (#2).

## 1. What phase 2 must achieve

Two security properties phase 1 does **not** provide, plus one capability:

- **P1 — seal the browser cookies.** The agent drives the browser (it *uses* your eBay /
  Nextdoor sessions — that's the job), but it must not be able to **extract the raw cookie
  values** and exfiltrate them. Today the agent shares the browser's uid and can `Read` the
  profile files.
- **P2 — no arbitrary code with network.** When a task runs code (doc editing), that code
  must not be able to phone home.
- **C1 — a compute workspace.** Offline doc tools (python-docx / openpyxl / pandoc / Pillow)
  so a task can edit *your actual .docx* preserving format, and produce deliverables.

## 2. The insight that reframes "no network"

The agent **is `claude -p`** — it must reach the Anthropic API over the internet to think.
So we can **never** air-gap the agent process itself. "No network" therefore cannot mean
"the agent has no internet." It means:

> The agent orchestrates (model access), but the **code it runs** executes in a
> **no-network jail** with the workspace + offline libraries. The model sees results; the
> code can't call out.

This is exactly the code-interpreter model (Claude's analysis tool, ChatGPT code interpreter):
a connected model, a sandboxed no-network execution environment. So P2 is about **where the
code-exec tool runs**, not about the agent's own connectivity.

Consequences:
- **Web-read tasks** (watch/price/inbox): agent has internet (model + browser + web tools),
  **no code-exec at all** (Bash/Write already disallowed). P1 (browser separation) is the
  whole game here.
- **Compute tasks** (resume/doc): agent has internet for the model; its **code-exec tool**
  targets a no-network jail holding the workspace + offline libs. P2 lives in that jail.

## 3. Three roles (independent of topology)

| Role | Holds | Must NOT have | Network |
|------|-------|---------------|---------|
| **app** | vault key, DB, scheduler, dashboard | untrusted code, browser | internet (model tokens, reach the agent) |
| **agent** | `claude -p`, task prompt, minted MCP tokens | vault key, DB, **cookie files** | internet (model, web, MCP) |
| **browser** | Playwright MCP + Chromium + the profile (cookies) | — | internet (real sites) |

Cookie-sealing (**P1**) = the **agent** and the **browser** must be **different identities**,
the profile readable only by the browser, and the agent talks to it over the **MCP protocol**
(a socket), never the filesystem. `browser_evaluate` stays excluded, so the agent also can't
read `document.cookie` in-page. Net: the agent acts as the logged-in user but never sees a raw
session token. This split is required in **either** topology below — it's the crux of P1.

Enabler: `@playwright/mcp` can run as an **SSE server** (`--port N`) instead of being spawned
as the agent's child. So the browser runs under its own identity and the agent connects to
`http://…/sse` from its `.mcp.json`. Feasible today.

## 4. Topology: A vs B (this is the decision)

Both implement the same three roles; they differ in **where the boundaries are drawn**.

### Option A — one container, multiple uids + namespaces
- `app` (root), `agent` (pwuser), `browser` (a new `browser` uid) all in **one container**.
- Browser MCP run as the `browser` uid in SSE mode; profile `700 browser`; agent connects
  over localhost. Cookie files unreadable to the agent. ✅ P1
- Compute code-exec wrapped in `unshare -n` (new empty network namespace) + a bwrap/bubblewrap
  filesystem jail. ✅ P2
- **Pros:** one image, one compose service, one thing to start/stop/back up. No Docker socket.
  Lowest operational surface.
- **Cons:** all roles share one kernel view + PID space unless we add more `unshare`; the
  boundaries are "namespaces inside a shared container" — real but softer. `unshare -n`
  per-exec is fiddly to get exactly right. A bug in one role is closer to the others.

### Option B — separate containers
- `app`, `agent`(+optional per-run), and `browser` as **distinct containers** on Docker
  networks. Cookies live in a volume only the `browser` container mounts — the app and agent
  filesystems never contain them. ✅ P1 (and stronger: separate filesystems, not just uids)
- Compute = a **no-network container** (attached to an `internal:` Docker network) the agent
  runs code in; web-read stays on the internet network. Network policy is **declarative**
  (Docker networks), not `unshare` plumbing. ✅ P2
- **Pros:** strongest isolation (separate kernels-eye-view, filesystems, PID spaces);
  blast-radius contained (a runaway run can't touch the app; a crashed run container is just
  gone); network segmentation is clean and declarative; scales/moves across hosts later.
- **Cons:** more moving parts; the app must **launch containers** → needs Docker API access.
  Mounting the raw Docker socket is a host-root escalation surface — **but you already run
  `socket_proxy`** (seen in `docker ps`), so the app can be given a **scoped** Docker API
  (create/start/stop within a label), which neutralizes most of that risk.

### Recommended middle: persistent split, not per-run churn
You don't need throwaway-per-run containers to get B's win. A **persistent 3-service compose**
— `app` / `agent` / `browser` — already isolates the crown jewels from the untrusted agent
(different containers, no shared vault/DB mount). The app **assembles the whole job** (prompt +
context + MCP config with freshly-minted tokens — it has the vault) and hands it to the agent
over a local socket / internal HTTP; the agent returns the result JSON. **The agent never needs
the vault**, because the app resolves every secret into the job. Per-run *workspace* hygiene is
still just a temp dir inside the agent (like phase 1) — no container creation, **no Docker
socket needed** for the common case. Add per-run throwaway compute containers only for the
code-exec jail (2b), via `socket_proxy`.

## 5. Scoring against your goals

| Goal | A (one container) | B / persistent split |
|------|-------------------|----------------------|
| **Versatile** | limited (one box, one shape) | ✅ per-role network/limits; scale/move later |
| **Stable** | fewer parts to break | ✅ blast-radius contained; app can't be killed by a run |
| **Secure** | good (soft boundaries) | ✅ strongest (separate fs/pid/net) |
| **Easy to manage** | ✅ one service | more services, but Compose-managed (you already run a multi-container stack) |
| **Works great** | yes | yes |

Given your goals lean **versatile + secure**, and your box already runs a `socket_proxy` +
`traefik` + `crowdsec` multi-container stack competently, **B (as the persistent split) fits
best**. The one real cost — orchestration — is largely absorbed by tooling you already run.

## 6. Two-context task flow (worked example: T2 resume)

1. **app** (scheduler fires) assembles the job, mints MCP tokens, picks capabilities.
2. **agent** (web-read, internet on) reads the job postings via the **browser** container
   (logged-in sessions, cookies sealed) → returns structured job data.
3. **app** hands the data + your bound `.docx` to a **compute** step.
4. **agent** (compute) runs `python-docx` in the **no-network jail** to tailor your actual
   resume file → emits the deliverable.
5. **app** delivers it via the existing email connector.

Power **or** reach, never both: the web-read context has reach (internet) but no code-exec;
the compute jail has code-exec but no reach.

## 7. Phasing (incremental + testable, like phase 1)

- **2b — compute workspace + no-network code-exec jail (P2 + C1). ✅ DONE (2026-08-05).**
  Enables format-preserving doc editing (resume). Shipped:
  - `compute` sidecar container on an `internal` (no-egress) network; `compute_server.py`
    (stdlib exec server, workdir-jailed, timeout-capped, token-auth), `compute` entrypoint mode.
  - `compute_mcp.py` — stdio MCP bridge (`run_python`/`run_shell`) the agent spawns; forwards
    to the sidecar; auto-computes the workdir from the run's cwd.
  - `documents` opt-in capability (read-safe; not in WRITE_CAPABILITIES). Preamble explains
    ./in (bound inputs) and ./out (deliverables). `mcp_runtime` adds the compute server +
    `mcp__compute` grant when held.
  - Runner stages bound BINARY assets → ./in, collects ./out → deliverables (binary blob kept),
    dedups against any JSON-listed deliverable of the same name.
  - **Verified end-to-end:** a bound .docx was tailored in place (Azure+Terraform added, role
    changed) with bold/size/color **preserved**, saved as one binary deliverable, all air-gapped.
    T5/A/D + tabs regression-clean; unit suite green (new tests across 5 files).
- **2a — cookie sealing (P1). ✅ DONE (2026-08-05).** Chosen approach: **separate uid, same
  container** (lower breakage than a separate container — keeps the noVNC login/verify in place).
  Shipped behind a flag (`browser_uid`, default 0 = OFF = the historical stdio path, unchanged):
  - A `browser` user (uid 1001) in the image, with a prewarmed npx cache.
  - `browser_server.py` — a per-run Playwright **SSE server** run as the browser uid (root drops
    to it via `Popen(user=)`); the agent connects over `http://127.0.0.1:<port>/mcp`. Per-run
    lifecycle (up for the run, down after) so the noVNC login still gets the profile between runs.
  - `mcp_runtime` rewrites the base `playwright` entry to the SSE URL when isolation is on.
  - Runner wraps the agent run (and `verify_login`) in the browser-server context.
  - entrypoint chowns the profile to the browser uid (0700); `login.sh` hands a freshly-seeded
    profile to the browser uid. `browser_evaluate` stays excluded (can't read `document.cookie`).
  - **Verified live:** agent runs as uid 1000, browser as uid 1001; agent **cannot read** the
    profile/cookies; T5 (eBay+Nextdoor login + inbox read), A (web_interact), and verify_login all
    work through the sealed browser; no browser lingers between runs. OFF path unchanged (nullcontext).
- Each ships behind a flag (like `agent_uid=0`), verified in-container, with the full task
  suite (T5/A/D + tabs) re-run before it's declared done.

## 9. Using the document sandbox (2b)

Turn on **Document sandbox** (`documents`) on a task (works in read mode). Bind a document
asset to edit it. In the prompt, tell the agent to use `run_python` to read `./in/<file>` and
write results to `./out/`. Anything in `./out/` becomes a downloadable deliverable. Optionally
set `COMPUTE_TOKEN` in `.env` for defense-in-depth (the sidecar is already internal-network-only).

## 8. Open questions to decide together

1. **Topology:** confirm B-as-persistent-split (recommended) vs A (one container).
2. **Per-run compute:** throwaway container via `socket_proxy` vs `unshare -n`/bwrap in the
   agent container. (Affects whether we touch the Docker API at all.)
3. **Order:** 2a (cookies) first — pure security — or 2b (compute) first — unlocks the resume
   feature you care about? They're independent.
4. **Browser container:** build our own from the Playwright image, or run the browser as a
   second uid inside the agent container (lighter, slightly softer)?

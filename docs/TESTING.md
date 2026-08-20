# Testing & QA

What's verified, and how to re-run the live checks. Automated unit tests are hermetic
(`./run-test.sh`); live checks run in the container against a real agent/browser.

## Automated suite
```
./run-test.sh            # full hermetic suite, green
```
Covers: safety gate + capabilities (read/web_interact/documents/write), agent argv +
privilege-drop plumbing + workspace staging/collection, MCP runtime (incl. compute + gating),
vault (incl. the first-boot key-race regression), runner/ledger/email/slack/web routes, parser
tolerance, and hardening rounds.

## Tracked collections / catalog (verified live)
- 43 hermetic tests in `tests/test_catalog.py`: DAO, lifecycle (dedupe / gone-keep / revive /
  owner-preservation / stable `first_seen`), **deterministic identity keying** (stable across
  agent-key churn, punctuation/case normalization, missing-field & no-identity fallback,
  disappear→reappear merge), **retention** (old-gone-unannotated pruned; active/annotated/recent
  kept; `0` = keep all), the conditional prompt block, the runner sidecar (upsert on success,
  skipped when off, best-effort on failure, untouched on `could_not_check`, identity threaded),
  and the web routes (form round-trip, identity-subset validation, annotation, cross-task guard,
  auth, render). Full suite: **736 passed, no regressions.**

## In-place document delivery (verified live)
- 8 hermetic tests in `tests/test_resume_delivery.py`: headless-LibreOffice `docx`→`pdf` render
  + `pdf_page_count` (multi-page detection; `0` on garbage), a produced sandbox file attached
  **verbatim** (exact bytes), `convert:"pdf"` yielding a real PDF, the markdown path staying
  backward-compatible, a missing produced file falling back cleanly, and a **regression guard**
  that `parse_result` preserves the `file`/`convert` attachment keys (dropping them silently
  degraded delivery to a blank doc).
- Live on the dev instance: a job task edited the real résumé **in place** and delivered
  `Resume - <co>.docx` (28,983 B, sizes `[11,12,16]`, **2 pages**) + a faithful
  `Resume - <co>.pdf` (70,825 B, 2 pages) + tailored cover letter — original fonts, size
  hierarchy, bullets, and the EARLIER PROFESSIONAL EXPERIENCE page break all intact, byte-verified
  from the archived deliverables.
- Live on the dev instance (python.org/jobs, identity = company+title): run 1 catalogued the
  postings with deterministic `company|title` keys; re-run → **0 new / all refreshed** (dedupe);
  a narrowed query marked the absent ones **gone but kept**; widening back **revived them onto the
  same rows with 0 duplicates** and owner annotations intact — the exact scenario that produced
  duplicate rows before deterministic keying. A non-catalog task wrote **0 catalog rows** (opt-in).
- Resume-tailoring flow (documents + Send Private Emails connector): a task picked 2 best-fit
  jobs and delivered a tailored resume + cover letter (`.docx`) per job to the owner's `+jobs`
  address.

## Observability / OpenTelemetry (hermetic + verified live)
- 6 hermetic tests: `tests/test_telemetry.py` (5) proves the feature is **inert by default**
  (`agent_env` adds **zero** `OTEL_*`/`CLAUDE_CODE_ENABLE_TELEMETRY` vars unless configured),
  that when configured it sets the right vars (HTTP not gRPC; `OTEL_LOG_USER_PROMPTS=0`), that
  `emit_run` is a no-op with no endpoint and **best-effort** (never raises) on an unreachable
  one, and that config reads the new env vars. `tests/test_scheduler.py` adds a **day-of-week
  regression guard**: day *names* (`mon,thu` / `tue,wed,fri`) resolve to the intended weekdays,
  and the *numeric* form is asserted NOT to (APScheduler's `from_crontab` reads numeric dow as
  0=Monday, which silently shifts weekday schedules — hence names).
- Verified live in a dev stack (Collector → Tempo → Grafana, `../monitoring`): understudy run
  spans land in Tempo, Claude Code events (`api_request`, `mcp_server_connection`, …) land
  redacted in the collector, and redaction (content keys deleted, values truncated to 512) was
  confirmed on all paths — edge-tested: a 300-char value survives intact, a 700-char value caps
  at exactly 512, and a sensitive `prompt` key is dropped. Grafana is bound to `127.0.0.1:3000`
  only (reachable via SSH tunnel, refused on the LAN IP); monitoring volume dirs are chowned to
  each container's uid at `0750`. Full suite: **742 passed, no regressions** (on a host without
  LibreOffice, the 3 `soffice` docx→pdf tests skip-fail; they pass in the container).

## Security & isolation (verified live, in-container)
- Agent (pwuser) **cannot** read `data/.secret.key` / `understudy.db` / `backups/`; app (root) can.
- Compute sandbox: **no internet egress**, **no `data/` access**.
- Read task cannot write files (`--disallowedTools`); two-lock write gate enforced.
- Global **read-only refuses** a write task ("Refusing to run"); nothing acted.

## Capabilities (verified live)
- **web read** — T5 (eBay/Nextdoor inboxes, memory-vault MCP, assets, secret binding).
- **web_interact** — A (Amazon/Best Buy prices, clicks through interstitials), D (campsite dates).
- **documents sandbox** — a bound `.docx` tailored in place with **formatting preserved**; an
  `.xlsx` generated from scratch. Air-gapped; output saved as a binary deliverable.
- **web_write** — full plan→approve→execute against the local **dummy shop** (below): the plan
  pass proposes but does NOT act; only the approved execute pass clicks "Buy Now".

### Re-running the web_write test safely (no real transaction)
```
docker exec -d understudy python3 /app/scripts/dummy_shop.py     # fake storefront on :8899
# create a write task (mode=WRITE, caps web+web_write) pointed at http://127.0.0.1:8899/
# run it (plan) -> approve the pending action -> run approved (execute)
docker exec understudy curl -s http://127.0.0.1:8899/log         # shows BUY / POST that happened
```
`scripts/dummy_shop.py` serves a "Buy Now" + "Post message" page and logs every action, so you
can exercise the write path with zero real-world effect.

## Notifications & email (verified live)
- **Slack**: bot posts to the channel; interactive **Accept/Decline** buttons for prompt
  proposals apply/decline correctly (idempotent on double-click). Write-task approvals also run
  from Slack: **Approve/Decline** on the proposed actions, then a **Run approved** button executes
  the batch — the same confirm-before-irreversible two-step as the dashboard, phone-reachable
  (proven end-to-end: approve → run → an app-mediated email actually sent).
- **Email**: plus-addressing routes to `owner+tag` (hostile `@` tags sanitized — can't escape to a
  third party); **third-party allowlist** allows listed recipients and refuses others; the **Send
  Private Emails** connector delivers to the owner (real send confirmed via SMTP).

## Data & self-management (verified live)
- **Secrets** CRUD + decrypt round-trip; status never leaks the value.
- **Assets** CRUD; binary uploads staged into the document sandbox.
- **MCP** read vs read/write gating across all four task/server/pass combinations; OAuth
  connect flows verified live — `m2m` (Authentik service token), interactive `oauth2` (Authentik
  user app, refresh token minted + reused), and `oauth_dcr` (discovery + dynamic registration,
  incl. a token-gated registration endpoint).
- **tracked_fields** → `observation_history` journal accumulates per-run values.
- **Self-improvement**: proposals accept (new `author='self'` prompt version) / decline (unchanged).
- **Chat about a task**: answers from the task's real live state; history persisted.

## Deployment / resilience (verified live)
- Clean redeploy (down→build→up) and `restart`: both containers healthy, **data persists**, DB
  integrity ok, backup-on-start fires.
- Dev = prod parity is on Linux (bind-mount permissions enforce, unlike macOS).

## Cookie sealing (phase 2a — DONE, verified live)
Browser runs as a separate uid (1001) from the agent (1000); profile is 0700 to the browser, so
the agent drives it but can't read the cookie files. Behind `UNDERSTUDY_BROWSER_UID` (0 = off).
- Agent (1000) **cannot** read the profile; browser (1001) owns it; app (root) can.
- Agent process = uid 1000, Playwright browser = uid 1001 (verified mid-run).
- T5 (eBay+Nextdoor login + inbox), A (web_interact), verify_login all work through the sealed
  browser; per-run browser server stops after each run (no lingering / no login conflict).
- OFF path (`browser_uid=0`) is `nullcontext` — the historical stdio browser, unchanged.

## Deferred (documented decisions)
- **T1** (flagship multi-account marketplace + messaging) — run last, most login-wall churn.
- **B** (Mealie MCP) — requires the owner's Mealie server.

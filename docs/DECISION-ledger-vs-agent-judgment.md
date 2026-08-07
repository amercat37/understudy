# Decision Record: App-Owned Ledger vs. Agent-Owned Judgment

**Status: DECIDED 2026-07-31 → Model B (hybrid). Implementation in progress.**
**Sam Rivera's decision, verbatim rationale:** "I do not [need a mathematically guaranteed
deletion alert]. This is not an uptime monitor. It is an LLM scheduler like ChatGPT
desktop or whatever Claude uses to do this kind of stuff. I trust the LLM in ChatGPT
desktop." → Con #1 explicitly accepted. Build the hybrid: agent judges, app persists
structured `state` for the task page + audit trail.

---

## The trigger

While hardening the change-detection core (R13), we hit the *same class of problem
three times in a row*:
- (A) a `no_change` run could wipe the ledger,
- (B) a partial/truncated snapshot could fire false "gone" alerts,
- (completeness) the app can't tell "item genuinely removed" from "page didn't load."

Sam Rivera's read: "one-shot is biting us a third time... I want this to work like the
ChatGPT Desktop scheduler — it just does it, tells me if it can't connect, retries next
time. We're pouring effort into 'missing items,' which is one of many things this app
does. Maybe this is the wrong choice."

## The real diagnosis (important — it is NOT "one-shot")

The ChatGPT scheduler is **also one-shot** — each scheduled run is a fresh invocation,
not a live process. What makes it feel effortless is that it **does not keep a rigid
external ledger and diff it**. It looks, compares against what it remembers telling you,
and reports its judgment ("here's what changed" / "couldn't reach the site").

Understudy does the opposite: the **app** owns a precise ledger (`observations` table)
and diffs snapshots itself — which forces it to demand a *perfect, complete snapshot
every run*. That demand is the root of all three problems. They are **not** caused by
one-shot execution; a persistent session would hit them too, because a long-lived agent
staring at a lazy-loading page *also* can't always tell a failed load from a deletion.
ChatGPT hasn't solved that — it just never exposes it, because it never promised
deterministic deletion detection.

So the fix is not "sessions instead of one-shot." It is **"let the agent judge, instead
of the app diffing."**

## The two architectures

### Model A — App-owned ledger (what exists today)
```
run → agent returns full items[] → app.ledger.reconcile() diffs items vs the
      observations table → app computes added/changed/removed
      → notify.   Requires a PERFECT complete snapshot every run (brittle).
```
Original rationale: LLMs are bad at "what's missing," so make the app detect deletions
deterministically. **In practice** that determinism needs perfect input the model can't
reliably give — so it was partly illusory, and it's where we keep fighting.

### Model B — Agent-owned judgment + stored memory (proposed)
```
run → app feeds the agent "what you reported LAST TIME" → agent looks at the live
      page, compares, returns {outcome, changes[], new state[]}
      → app PERSISTS the new state (no diff) and notifies off `changes`.
      couldn't reach site → outcome="could_not_check" → quiet, retry next schedule.
```
The app becomes **memory + scheduler + delivery**; the agent does the seeing *and* the
judging. This is the ChatGPT-scheduler model, on Claude.

## Proposed agent contract (Model B)

```json
{
  "outcome": "no_change" | "changes" | "could_not_check" | "needs_login",
  "summary": "one-line, human",
  "changes": ["New: Sony WH-1000XM5 — $278", "Gone: the Bose listing", "Changed: AirPods $249→$219"],
  "state":   [ {"key":"...", "title":"...", "url":"...", "attributes":{...}} ],
  "note":    "why I couldn't check, if applicable",
  "deliverables": [ ... ]
}
```
- `state` = full current set, stored as next run's memory + shown on the task page.
- `changes` = the agent's own diff-with-judgment → straight to Slack/email.
- Deletion detection becomes a **comparison task** ("here's your prior list, here's the
  page — what's gone?"), which the model does well, not app arithmetic on a snapshot the
  model can't reliably deliver.
- The completeness question answers itself: the agent, which is *looking at the page*,
  decides "page broken → could_not_check" vs "genuinely gone." The app never guesses.

## File-level impact

- **Delete:** `ledger.reconcile` diff engine + removal debounce/collapse machinery;
  `miss_count` + thresholds; `dedupe.py` legacy path; the no_change-wipe guard; the
  flag/count completeness policing.
- **Keep untouched (all architecture-neutral):** scheduler, run-lock, auth/vault,
  container + noVNC, dashboard, `notify` fan-out, safety gate, MCP wiring, transition-only
  alerts (R13-D), $0-cost hide (R13-E), volatile-field guidance (R13-C).
- **Rewrite:** `safety.system_preamble` (new contract); `agent.parse_result` +
  `AgentResult` (new fields); `runner` step 4 (persist state + notify off `changes`,
  ~40 lines simpler); `ledger.py` shrinks to a thin `save_state`/`load_state`;
  `notify.format_delta` reads `changes`.
- **Add:** feed prior `state` into the prompt (same pattern as `_asset_context`).
- **Net: deletes more than it adds.** A focused refactor of the middle, not a rewrite.

## Pros
1. Kills the whole problem class (no_change wipes, partial-load false removals,
   completeness) — structurally, because there's no app diff left to fool.
2. Matches Sam Rivera's mental model: "just does it; tells me if it can't; retries next time."
   The schedule IS the retry.
3. Generalizes to every watch type (item lists, rank changes, "summarize new posts") on
   one path — no bespoke logic per task shape.
4. Plays to the model's strength (judge/compare/flag-broken), not its weakness (perfect
   complete structured data every run).
5. Less code, smaller surface, fewer bugs — the most-fought module becomes a store.

## Cons (the honest ones)
1. **Loses *deterministic* deletion detection** — "gone" is now the model's judgment, not
   computed fact; it could miss one or invent one. Mitigation: feed the explicit prior
   list (comparison, not recall); it re-sees the real page each run so a bad call
   self-heals next run. **This con is the whole ballgame — see the decisive question.**
2. Harder to unit-test / audit — the old diff was reproducible; now tests verify plumbing,
   not judgment quality. You trust the model more.
3. Prompt grows with watched-set size (feeding prior state). Fine for dozens; a
   hundreds-item watch needs a summarized memory. Context limit, not cost (subscription
   isn't metered).
4. Structured history gets fuzzier — app fingerprints gave clean price-history-style data;
   agent-maintained `state` is less rigid across runs.
5. Some R13 work (A/B/completeness) gets superseded/deleted. C/D/E carry over. Small sunk
   cost.

## Recommendation (Claude's)
Do it, but the **hybrid**: the agent judges, but the app STILL persists the structured
`state` for the task page and audit trail. Keeps the "here's what I'm watching" UI and a
lookback history while moving the fragile *judgment* to where the evidence is. Addresses
cons 2 and 4 without reviving the brittleness.

Why this is the *right* choice and not merely a different one: every problem we hit traces
to one root — **we asked a probabilistic tool for deterministic input and then did exact
math on it.** Model B asks the probabilistic tool for a *judgment*, which is what it's
reliable at. That's not moving the problem around; it's putting the work where the
capability is.

## The decisive question (for Sam Rivera to sit with)
**Con #1 is the whole decision.**
- If "I need a mathematically guaranteed alert the instant something is deleted" is a HARD
  requirement → keep Model A (the ledger) and we keep grinding on completeness.
- If "tell me what changed, be honest when you can't check, like ChatGPT does" is the real
  bar → Model B (hybrid) is the better app and we stop fighting.

Everything Sam Rivera has said points at the second. But it is his call, and it is reversible
only at moderate cost once built.

## If we proceed — suggested first step
Prototype Model B's contract on ONE task (don't migrate everything) so Sam Rivera can *feel* it
before committing. Then migrate, deleting the ledger diff.

## Outcome

Model B (agent judgment) was chosen and built. This document is retained as the
original design rationale.

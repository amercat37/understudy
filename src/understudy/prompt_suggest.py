"""Understudy — the prompt coach.

When you add or edit a task, we can send your draft prompt to Claude and get a
clearer, tightened version back. Understudy runs scheduled agents that work
unattended and report (or deliver) results to you — a task might watch a page for
changes, summarize something fresh each run, produce and email a document, look
things up through a bound MCP server, or read your bound assets. Watch-for-changes
is only one kind of task, not the default. The coach keeps your FULL intent,
sharpens it, and reminds the agent it must not act on the outside world (buy, bid,
send, reply, post, delete) — only read, use its bound tools, and report/deliver to
you. It is **mode-aware**: for a read task it keeps the agent read-only; for a write
task it keeps the task's state-changing actions (which run through the plan→approve→
execute flow), rather than telling it to be read-only. You always see the suggestion and
choose to keep your own wording or accept it; nothing is auto-applied.

This is a plain ``claude -p`` text call — no browser, no MCP, no tools. The
subprocess is injected (``run_cli``) so tests never spawn a real process.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Callable

from .agent import agent_env
from .config import Settings
from .logging_setup import get_logger

log = get_logger("prompt_suggest")

RunCli = Callable[[list[str], dict, int], "tuple[int, str, str]"]

_HEAD = """You refine a task prompt for Understudy, a general assistant that runs
scheduled, unattended, and reports or delivers results back to the one owner who set
it up. A task can be any of several kinds — do NOT assume it is a change-watch:
- watch: check a page/account and report what is NEW or CHANGED since last time
- digest: summarize the current state fresh each run (there is no "nothing new")
- deliverable: produce a document (resume, list, report) that the app saves and can
  email to the owner
- data/MCP: look something up through a tool or connected server the owner bound
- utility/test: retrieve and report bound assets, secrets, or other configured inputs
Many tasks mix these. Work out which kind(s) this draft is and refine accordingly.

When a task summarizes a LIST of items with a per-item takeaway/blurb (e.g. "top 5
posts, one line each"), make two things explicit so the owner actually gets a good
result: (a) INFER each one-line takeaway from what's already visible in the listing
(title, source/domain, score, snippet) WITHOUT opening each item's link — only open an
item when its title alone is too vague — so every run is fast and every item gets a
takeaway; and (b) for a short digest, have the agent REPORT the items inline in the
message it sends the owner, one line per item INCLUDING its takeaway, rather than
burying the digest in a separately-attached document (reserve a produced/attached file
for genuinely long or formatted deliverables the owner asked to keep). Don't let
"summarize each" silently turn into "open and read every link on every run", and don't
let a short inline digest turn into an attachment the owner has to open.
"""

# Read tasks: the agent must not change the outside world.
_READ_POSTURE = """
Understudy is read-only TOWARD THE OUTSIDE WORLD: the agent may log in (with sessions
the owner already seeded), navigate, read, use bound tools/MCP servers, and produce
documents — but it must never buy, bid, sell, send, reply, post, comment, delete, or
otherwise change anything on a site, and never contact any third party. Notifying the
OWNER (Slack/email to their own address) and producing deliverables for the owner are
allowed and normal.

RULES for your rewrite:
1. PRESERVE EVERY GOAL in the draft. Never drop, refuse, or quietly narrow something the
   owner asked for. If a goal would require acting on the outside world (a write, or
   contacting a third party), KEEP it and flag the tension in "notes" — do NOT delete it
   and do NOT replace it with a prohibition.
2. Do not invent restrictions the owner did not ask for. One brief read-only reminder is
   enough; do NOT pile on bans against things the task legitimately needs to do — reading
   a bound asset, using a bound MCP tool, and producing a file/deliverable are all allowed.
3. Only add "report just what's NEW since last time" when this actually is a watch task.
   For a digest, deliverable, data/MCP, or utility task, do not force it into that mold.
4. Make it clear, specific, and unambiguous: what to do, what counts as success, what to
   report or deliver, and how to notify the owner.

Return ONLY a JSON object, no prose, exactly:
{"suggestion": "<the improved prompt, preserving all goals>",
 "notes": "<one or two short lines: what you clarified, and flag any goal that may not be
 possible read-only — without removing it>"}

User's draft prompt:
"""

# Write tasks: the agent MAY take state-changing actions, but through the approval flow —
# each run it PLANS actions the owner approves before anything happens. So keep write intents.
_WRITE_POSTURE = """
This task is in WRITE mode — it MAY take the state-changing actions the owner asks for,
through a safe two-step flow: on each run the agent PLANS its action(s) and the owner
APPROVES each one before anything happens (nothing runs unattended; spending money,
contacting a third party, and deletes always ask the owner first). So KEEP the task's
write intents — do NOT strip them or tell the agent to be read-only. Reading, using bound
tools/MCP servers, producing deliverables, and notifying the owner are all still normal.

RULES for your rewrite:
1. PRESERVE EVERY GOAL in the draft — INCLUDING its write actions. Never strip a
   state-changing action or replace it with a read-only reminder. Refine each action to be
   specific (exact target, amount, recipient), since each is shown to the owner to approve
   before it runs.
2. Do not invent restrictions or actions the owner did not ask for. Reading assets, using
   bound MCP tools, producing deliverables, AND the task's stated write actions are all
   allowed — just don't add actions beyond what the task asks.
3. Only add "report just what's NEW since last time" when this actually is a watch task.
   For a digest, deliverable, data/MCP, or utility task, do not force it into that mold.
4. Make it clear, specific, and unambiguous: what to do, what counts as success, what to
   report or deliver, and how to notify the owner.

Return ONLY a JSON object, no prose, exactly:
{"suggestion": "<the improved prompt, preserving all goals including write actions>",
 "notes": "<one or two short lines: what you clarified, and what the owner should scrutinize
 before approving (spending money, contacting someone, deletes)>"}

User's draft prompt:
"""


def _coach_prompt(write_mode: bool) -> str:
    return _HEAD + (_WRITE_POSTURE if write_mode else _READ_POSTURE)


# Phrases that imply acting on a third party / outside service (a WRITE), which
# read-only Understudy will refuse. "email/slack/notify ME" is a self-notify and
# is intentionally NOT flagged.
_WRITE_PATTERNS = [
    (r"\bmessage\s+(the\s+seller|him|her|them|cody|the\s+listing)", "message a seller/third party"),
    (r"\breply(\s+to)?\b", "reply to someone"),
    (r"\bsend\s+(a|him|her|them|the\s+seller).{0,24}(message|note|dm)", "send a message"),
    (r"\bcontact\b", "contact someone"),
    (r"\bbid\b", "bid"),
    (r"\b(buy|purchase|place an order|check ?out)\b", "buy/purchase"),
    (r"\bmake an offer\b", "make an offer"),
    (r"\bpost\s+(a|an|to)\b", "post"),
]


# Cues that a matched write-verb is NOT actually an instruction to act on a third
# party, so we must NOT warn. A negation ("never bid"), a self-notification ("send a
# slack message", "email me"), or the owner narrating history ("I just tried to buy…")
# all contain write verbs but are not requests to write. Checked per clause.
_NEGATION = re.compile(
    r"\b(never|don'?t|do not|not allowed|not|no|without|avoid|refrain|cannot|"
    r"can'?t|won'?t|read[- ]?only|look,? don'?t touch|just look|only look)\b")
_SELF_NOTIFY = re.compile(
    r"\b(slack|e-?mail|notify|dm me|text me|ping me|message me|let me know|"
    r"tell me|send me|remind me)\b")
_NARRATION = re.compile(
    r"\b(i just|i had|i've|i have|i already|already|i tried|i attempted|tried to|"
    r"attempted to|ghosted|was ghosted|last time|earlier|here is|here's)\b")


def _contradiction_warnings(draft: str, write_mode: bool = False) -> list:
    """Flag phrases that ask the agent to WRITE on / contact a third party (which
    read-only Understudy refuses). Scans clause-by-clause and skips any clause that is
    a negation, a self-notification, or the owner narrating history — so 'never bid',
    'send a slack message', and 'I just tried to buy it' no longer false-alarm. This is
    a lightweight hint; the coach's own notes are the real semantic tension-check.

    In WRITE mode these are not contradictions — the task is allowed to act (via the
    approval flow) — so we emit no such warnings."""
    if write_mode:
        return []
    seen, out = set(), []
    # Split on sentence punctuation AND coordinating conjunctions/commas, so a genuine
    # write verb is judged on its OWN sub-clause — "slack me X, and also reply to Y"
    # must still warn on 'reply' even though the sibling clause is a self-notify.
    for clause in re.split(r"[.\n;!?/,]+|\s+and\s+|\s+but\s+|\s+then\s+", draft.lower()):
        if _NEGATION.search(clause) or _SELF_NOTIFY.search(clause) or _NARRATION.search(clause):
            continue
        for pattern, label in _WRITE_PATTERNS:
            if label not in seen and re.search(pattern, clause):
                seen.add(label)
                out.append(f"This asks the agent to {label} — that's a write action on an "
                           f"outside service, which Understudy refuses in read-only mode. "
                           f"(Notifying yourself by Slack/email is fine.)")
    return out


@dataclass
class Suggestion:
    ok: bool
    suggestion: str = ""
    notes: str = ""
    error: str = ""
    warnings: list = field(default_factory=list)


def _default_run_cli(argv: list[str], env: dict, timeout: int) -> "tuple[int, str, str]":
    proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def _build_argv(settings: Settings, draft: str, write_mode: bool = False) -> list[str]:
    argv = [settings.claude_bin, "-p", _coach_prompt(write_mode) + draft,
            "--output-format", "json"]
    if settings.claude_model:
        argv += ["--model", settings.claude_model]
    return argv


def _extract_json(text: str) -> dict | None:
    text = text.strip()
    # Claude Code JSON mode wraps the answer in {"result": "..."}; unwrap first.
    try:
        outer = json.loads(text)
        if isinstance(outer, dict) and "result" in outer:
            text = str(outer["result"]).strip()
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None


def suggest(settings: Settings, draft: str, run_cli: RunCli = _default_run_cli,
            write_mode: bool = False) -> Suggestion:
    draft = (draft or "").strip()
    if not draft:
        return Suggestion(ok=False, error="empty prompt")
    warnings = _contradiction_warnings(draft, write_mode)  # computed regardless of the coach call
    argv = _build_argv(settings, draft, write_mode)
    env = agent_env(settings, dict(os.environ))
    try:
        rc, out, err = run_cli(argv, env, settings.suggest_timeout_s)
    except subprocess.TimeoutExpired:
        return Suggestion(ok=False, error="the prompt coach timed out", warnings=warnings)
    except FileNotFoundError:
        return Suggestion(ok=False, error=f"claude binary not found: {settings.claude_bin!r}",
                          warnings=warnings)
    if rc != 0 and not out.strip():
        return Suggestion(ok=False, error=(err or "claude failed").strip()[:300], warnings=warnings)
    payload = _extract_json(out)
    if not payload or not str(payload.get("suggestion", "")).strip():
        log.warning("prompt coach returned no usable suggestion")
        return Suggestion(ok=False, error="no suggestion returned", warnings=warnings)
    return Suggestion(
        ok=True,
        suggestion=str(payload["suggestion"]).strip(),
        notes=str(payload.get("notes", "")).strip(),
        warnings=warnings,
    )

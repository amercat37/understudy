"""Understudy — a self-hosted, read-only AI agent that watches your accounts.

It runs on your Claude subscription (no metered API), drives a real browser to
read your logged-in accounts on a schedule, and pings you on Slack when
something new turns up. Read-only by default; gated so future write access is
opt-in and deliberate.

See docs/ARCHITECTURE.md for the map and docs/SECURITY.md for the safety model.
"""

__version__ = "1.1.1"

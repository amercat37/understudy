#!/usr/bin/env bash
# Understudy container entrypoint.
#
#   schedule+web  (default) — sync tasks, then run the dashboard + scheduler.
#   schedule                — scheduler only.
#   serve                   — dashboard only.
#   mcp                     — MCP control server on stdio.
#   login <url>             — start the noVNC browser to seed a login (see login.sh).
#   <anything else>         — passed straight to the `understudy` CLI.
set -euo pipefail

# The compute sidecar (phase 2b) runs ONLY the air-gapped exec server — none of the app
# setup below (no DB, no browser, no privilege lockdown, no data/ mount). Branch early so
# a data-less, internet-less container comes straight up. See docs/DESIGN-phase2-sandbox.md.
if [ "${1:-}" = "compute" ]; then
  echo "[entrypoint] starting compute sandbox exec server"
  exec python3 -m understudy.compute_server
fi

mkdir -p /app/data /app/logs /app/data/browser-profile

# --- Best-effort rotating DB backup on start -------------------------------
# A consistent SQLite snapshot (backup API — never a raw file copy, which can
# capture a torn WAL) taken BEFORE the app opens the DB. Guards against the
# corruption/mistake we hit once; keeps the last 10. Integrity-checked so we
# never overwrite good backups with a corrupt source. Must never block boot —
# any failure here is logged and ignored.
if [ -f /app/data/understudy.db ]; then
  python3 - <<'PY' || echo "[entrypoint] WARN: startup DB backup skipped"
import sqlite3, os, glob, time
os.makedirs("/app/data/backups", exist_ok=True)
src = sqlite3.connect("/app/data/understudy.db")
if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
    src.close()
    raise SystemExit("[entrypoint] DB failed integrity check — refusing to overwrite backups")
stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
dst_path = f"/app/data/backups/understudy-{stamp}.db"
dst = sqlite3.connect(dst_path)
src.backup(dst)
dst.close(); src.close()
for old in sorted(glob.glob("/app/data/backups/understudy-*.db"))[:-10]:
    os.remove(old)
print(f"[entrypoint] DB backup -> {dst_path}")
PY
fi

# Point the Playwright MCP at the SAME bundled Chromium the interactive login uses.
# @playwright/mcp otherwise defaults to the 'chrome' channel (Google Chrome), which
# this image does not ship — so scheduled agent runs could not launch a browser.
# Resolve the shipped Chromium at startup (glob, like login.sh) and inject it as
# --executable-path so it survives a base-image Chromium bump. Idempotent.
CHROME="$(ls -1 /ms-playwright/chromium-*/chrome-linux/chrome 2>/dev/null | head -1 || true)"
if [ -n "$CHROME" ] && [ -f /app/.mcp.json ]; then
  python3 - "$CHROME" <<'PY' || echo "[entrypoint] WARN: could not set Playwright browser path"
import json, sys
p, chrome = "/app/.mcp.json", sys.argv[1]
d = json.load(open(p))
args = d["mcpServers"]["playwright"]["args"]
if "--executable-path" not in args:
    args += ["--executable-path", chrome]
    json.dump(d, open(p, "w"), indent=2)
    print(f"[entrypoint] Playwright MCP browser -> {chrome}")
else:
    print("[entrypoint] Playwright MCP browser path already set")
PY
fi

# --- Agent privilege drop: lock the crown jewels to root ---------------------
# When UNDERSTUDY_AGENT_UID is set (compose passes 1000=pwuser), the task-run agent
# subprocess is executed as that non-root user (see agent.py). For that to actually
# protect anything we must, as root at boot: (a) make the vault key + DB unreadable to
# the agent user, and (b) make the things the agent legitimately needs (browser profile,
# a writable HOME + scratch) owned by it. See docs/SECURITY-agent-isolation.md.
AGENT_UID="${UNDERSTUDY_AGENT_UID:-0}"
AGENT_GID="${UNDERSTUDY_AGENT_GID:-$AGENT_UID}"
AGENT_HOME="${UNDERSTUDY_AGENT_HOME:-/home/pwuser}"
# Cookie sealing (phase 2a): when a browser uid is set, the browser runs as THAT uid and the
# profile is owned by it, 0700 — so the agent (a different uid) can't read the cookies. When
# unset, the agent owns the profile (it drives Playwright itself, as before).
BROWSER_UID="${UNDERSTUDY_BROWSER_UID:-0}"
BROWSER_GID="${UNDERSTUDY_BROWSER_GID:-$BROWSER_UID}"
BROWSER_HOME="${UNDERSTUDY_BROWSER_HOME:-/home/browser}"
if [ "$AGENT_UID" != "0" ]; then
  # The persistent Chromium profile: owned by the BROWSER uid when isolation is on (so the
  # agent can't read the cookies), else by the agent (which drives Playwright itself).
  if [ "$BROWSER_UID" != "0" ]; then
    mkdir -p "$BROWSER_HOME"
    chown "$BROWSER_UID:$BROWSER_GID" "$BROWSER_HOME" 2>/dev/null || true
    chown -R "$BROWSER_UID:$BROWSER_GID" /app/data/browser-profile 2>/dev/null || true
    chmod 700 /app/data/browser-profile 2>/dev/null || true
    echo "[entrypoint] cookie sealing ON: browser uid=$BROWSER_UID owns the profile (0700); agent uid=$AGENT_UID cannot read it"
  else
    chown -R "$AGENT_UID:$AGENT_GID" /app/data/browser-profile 2>/dev/null || true
  fi
  #  - a writable HOME (Claude Code config + npm/npx caches) and a scratch cwd base
  mkdir -p /app/agent-work "$AGENT_HOME"
  chown "$AGENT_UID:$AGENT_GID" /app/agent-work && chmod 700 /app/agent-work
  chown -R "$AGENT_UID:$AGENT_GID" "$AGENT_HOME" 2>/dev/null || true

  # Things the dropped agent MUST NOT read — lock to root only:
  for f in /app/data/.secret.key \
           /app/data/understudy.db /app/data/understudy.db-wal /app/data/understudy.db-shm \
           /app/data/understudy.db.corrupt /app/data/understudy.db.recovered-backup; do
    [ -e "$f" ] && chown root:root "$f" && chmod 600 "$f"
  done
  [ -d /app/data/backups ] && chown -R root:root /app/data/backups && chmod 700 /app/data/backups
  [ -d /app/data/tasks ]   && chown -R root:root /app/data/tasks   && chmod 700 /app/data/tasks
  # data/ itself: traversable so the agent can reach browser-profile, but NOT listable,
  # and its direct files stay root-readable-only via their own 600 modes above.
  chmod 711 /app/data
  # Any data files root creates AFTER this (fresh -wal/-shm, backups, logs) default to
  # owner-only, so a runtime-created WAL can't leak plaintext config to the agent user.
  umask 077
  echo "[entrypoint] agent privilege drop ON: agent uid=$AGENT_UID; vault key + DB locked to root; browser-profile + $AGENT_HOME owned by agent"
fi

mode="${1:-schedule+web}"

case "$mode" in
  schedule+web)
    echo "[entrypoint] doctor:"
    understudy doctor || true
    echo "[entrypoint] starting dashboard on :${WEB_PORT:-8765}, scheduler, and Slack listener"
    understudy serve &    SERVE=$!
    understudy schedule & SCHED=$!
    # The Slack listener is AUXILIARY and exits 0 immediately when interactive
    # Slack isn't configured (no app token) — so it must NOT be treated as a fatal
    # child, or the container would crash-loop for everyone without a Slack app
    # token. It's best-effort (the SDK auto-reconnects on drops).
    understudy slack &    SLACK=$!
    trap 'echo "[entrypoint] shutting down"; kill $SERVE $SCHED $SLACK 2>/dev/null || true; wait 2>/dev/null || true' TERM INT
    # Supervise only the two critical services. If either the dashboard or the
    # scheduler dies, stop everything and exit non-zero so restart:unless-stopped
    # recreates a healthy container.
    while kill -0 "$SERVE" 2>/dev/null && kill -0 "$SCHED" 2>/dev/null; do
      sleep 5
    done
    echo "[entrypoint] dashboard or scheduler exited — restarting container"
    kill $SERVE $SCHED $SLACK 2>/dev/null || true
    wait 2>/dev/null || true
    exit 1
    ;;
  schedule)
    exec understudy schedule
    ;;
  serve)
    exec understudy serve
    ;;
  mcp)
    exec understudy mcp
    ;;
  login)
    shift
    exec /app/scripts/login.sh "$@"
    ;;
  *)
    exec understudy "$@"
    ;;
esac

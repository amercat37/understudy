#!/usr/bin/env bash
# Understudy — seed a login by driving the container's browser from your laptop.
#
# The scheduled agent runs headless and cannot clear a login form or a 2FA
# prompt. This helper opens the SAME persistent browser profile the agent uses,
# on a virtual display, and exposes it as a web page (noVNC) so you can drive it
# over an SSH tunnel: click through the login, type your password and 2FA code
# in the live browser, and the session is saved into the profile for the agent.
#
# Usage (inside the container):
#   /app/scripts/login.sh https://www.ebay.com
#
# Typical flow from your Mac:
#   ssh -L 6080:127.0.0.1:6080 you@your-box     # tunnel the viewer
#   docker compose exec understudy /app/scripts/login.sh https://www.ebay.com
#   # open http://127.0.0.1:6080/vnc.html  → log in → close the tab when done
#
# One consistent browser, one IP: because you log in on the box's browser and
# the agent reuses that exact profile, sessions live far longer than a profile
# seeded from a different machine.
set -euo pipefail

URL="${1:-about:blank}"
PROFILE="${UNDERSTUDY_PROFILE_DIR:-/app/data/browser-profile}"
DISPLAY_NUM=":99"
VNC_PORT=5900
NOVNC_PORT=6080

echo "[login] profile: $PROFILE"
mkdir -p "$PROFILE"

# Pause scheduled tasks for the duration of this login. The scheduled agent and
# this interactive browser share one Chromium profile, which Chromium locks to a
# single instance — a run firing mid-login would collide. We resume exactly the
# tasks we paused when this script exits (tasks you'd already paused stay paused).
echo "[login] pausing scheduled tasks while you log in…"
PAUSED="$(understudy pause-all 2>/dev/null || true)"
[ -n "$PAUSED" ] && echo "[login] paused: $(echo "$PAUSED" | tr '\n' ' ')"

# Arm the resume trap NOW — before anything that could fail (lock, Xvfb, browser)
# — so a failure never leaves your tasks silently paused.
cleanup() {
  pkill -P $$ 2>/dev/null || true
  if [ -n "${PAUSED:-}" ]; then
    echo "[login] resuming tasks…"
    echo "$PAUSED" | xargs -r understudy resume 2>/dev/null || true
  fi
  # This login wrote the profile as root; hand it to whoever drives the browser on runs so a
  # task can run immediately after seeding (no wait for the next boot-time chown). With cookie
  # sealing on that's the BROWSER uid (which owns the profile 0700); otherwise the agent uid.
  OWN_UID="${UNDERSTUDY_BROWSER_UID:-0}"; OWN_GID="${UNDERSTUDY_BROWSER_GID:-$OWN_UID}"
  if [ "$OWN_UID" = "0" ]; then OWN_UID="${UNDERSTUDY_AGENT_UID:-0}"; OWN_GID="${UNDERSTUDY_AGENT_GID:-$OWN_UID}"; fi
  if [ "$OWN_UID" != "0" ] && [ -d "$PROFILE" ]; then
    chown -R "$OWN_UID:$OWN_GID" "$PROFILE" 2>/dev/null || true
  fi
}
trap cleanup EXIT

# pause-all only stops FUTURE fires; a run already in flight still holds the
# profile. Acquire the SAME cross-process run lock the agent uses (flock on the
# shared file) so we block until any in-flight run finishes, and hold it for the
# whole login so a run can't start on the profile underneath us. fd 9 is released
# automatically when this script exits.
LOCKFILE="${UNDERSTUDY_RUN_LOCK:-/tmp/understudy-run.lock}"
exec 9>"$LOCKFILE"
echo "[login] acquiring the run lock (waiting for any in-flight run to finish)…"
flock 9
echo "[login] run lock held — safe to drive the browser."

# 1. Virtual display + a minimal window manager.
Xvfb "$DISPLAY_NUM" -screen 0 1280x900x24 >/tmp/xvfb.log 2>&1 &
sleep 1
export DISPLAY="$DISPLAY_NUM"
fluxbox >/tmp/fluxbox.log 2>&1 &

# 2. A real, headful Chromium on the persistent profile — launched straight from
#    the browser binary Playwright ships, so no Node module is required. The
#    Playwright MCP server reuses this exact same profile for scheduled runs.
#    --no-sandbox is required because the container runs as root.
CHROME="$(ls -1 /ms-playwright/chromium-*/chrome-linux/chrome 2>/dev/null | head -1)"
if [ -z "$CHROME" ]; then
  echo "[login] ERROR: no Chromium binary found under /ms-playwright"; exit 1
fi
echo "[login] launching browser: $CHROME"
# Clear any stale single-instance lock from a previous hard stop.
rm -f "$PROFILE/SingletonLock" "$PROFILE/SingletonCookie" "$PROFILE/SingletonSocket" 2>/dev/null || true
"$CHROME" \
  --user-data-dir="$PROFILE" \
  --no-sandbox --disable-gpu --disable-dev-shm-usage \
  --no-first-run --no-default-browser-check --disable-features=Translate \
  --window-position=0,0 --window-size=1280,900 --start-maximized \
  "$URL" >/tmp/chrome.log 2>&1 &
sleep 3

# 3. Bridge the display to VNC, then to a browser via noVNC.
x11vnc -display "$DISPLAY_NUM" -nopw -forever -shared -rfbport "$VNC_PORT" >/tmp/x11vnc.log 2>&1 &
sleep 1
echo "[login] noVNC on http://127.0.0.1:${NOVNC_PORT}/vnc.html  (tunnel this port)"
echo "[login] log in + clear 2FA in the browser, then Ctrl-C here when done."
websockify --web=/usr/share/novnc "$NOVNC_PORT" "localhost:${VNC_PORT}"

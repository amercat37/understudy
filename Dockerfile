# Understudy image.
#
# We build on the official Playwright image because it already ships Node.js, a
# real Chromium, and all the system libraries a headful browser needs — exactly
# what the Playwright MCP server and the interactive noVNC login require. On top
# of that we add Python (the orchestrator), the Claude Code CLI (the brain), and
# the noVNC stack (so you can seed a login remotely over an SSH tunnel).
FROM mcr.microsoft.com/playwright:v1.49.0-jammy

# Exact tool versions — the set tested together. Floating "@latest" made every rebuild
# (and every browser launch) pick up whatever was newest. Upgrade deliberately: bump
# these on a branch, rebuild, test, merge. PLAYWRIGHT_MCP_VERSION must match the pin in
# .mcp.json and src/understudy/browser_server.py (a test enforces it).
ARG CLAUDE_CODE_VERSION=2.1.341
ARG PLAYWRIGHT_MCP_VERSION=0.0.87
ARG PIP_VERSION=26.3.1

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Python + the noVNC stack for interactive login (Xvfb virtual display,
# x11vnc bridge, noVNC/websockify web viewer, a tiny window manager).
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv python3-pip \
        xvfb x11vnc novnc websockify fluxbox \
    && rm -rf /var/lib/apt/lists/*

# LibreOffice (headless Writer) — faithful .docx rendering in the air-gapped compute
# sandbox: exact page counting (render→PDF→count) and .docx→PDF delivery, all offline.
# Carlito/Liberation are metric-compatible substitutes for Calibri/Arial/Times so
# documents (e.g. resumes) paginate and render the way Word lays them out.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libreoffice-writer fonts-crosextra-carlito fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# The Claude Code CLI — the reasoning brain, run headless on your subscription.
RUN npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}

# A Python virtualenv — avoids pip "externally-managed"/version differences
# across base-image releases, and keeps the app's deps off the system Python.
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"
RUN pip install --no-cache-dir "pip==${PIP_VERSION}"

WORKDIR /app

# Python deps first for layer caching. constraints.txt pins the exact versions (see it).
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

# App source + install the console script (`understudy`).
COPY pyproject.toml ./
COPY src ./src
COPY .mcp.json ./
COPY scripts ./scripts
RUN pip install --no-cache-dir -e . -c constraints.txt \
    && chmod +x scripts/*.sh

# Pre-fetch the Playwright MCP server so the first run isn't slowed by npx.
RUN npx -y @playwright/mcp@${PLAYWRIGHT_MCP_VERSION} --help >/dev/null 2>&1 || true

# The task-run agent runs privilege-dropped as pwuser (uid 1000, shipped by the base
# image) — see docs/SECURITY-agent-isolation.md. npx caches per-user, so warm pwuser's
# cache at build time too; otherwise the first dropped run would re-fetch @playwright/mcp
# (slow, and fragile if egress is ever restricted). Best-effort. `su - ` sets pwuser's HOME.
RUN su - pwuser -c 'npx -y @playwright/mcp@${PLAYWRIGHT_MCP_VERSION} --help >/dev/null 2>&1' || true

# Cookie sealing (phase 2a, opt-in): the Playwright browser can run as a SEPARATE non-root
# user (uid 1001) from the agent (1000), so the agent can't read the profile's cookie files.
# Create that user + warm ITS npx cache so a browser-isolated run doesn't re-fetch at runtime.
RUN useradd -u 1001 -m -s /bin/bash browser 2>/dev/null || true \
    && su - browser -c 'npx -y @playwright/mcp@${PLAYWRIGHT_MCP_VERSION} --help >/dev/null 2>&1' || true

# Data (SQLite + browser profile) and logs are volumes; created by the entrypoint.
VOLUME ["/app/data", "/app/logs"]

# Localhost dashboard (published to loopback only by compose).
EXPOSE 8765
# noVNC login viewer (only when you run scripts/login.sh; loopback only).
EXPOSE 6080

ENTRYPOINT ["/app/scripts/entrypoint.sh"]
CMD ["schedule+web"]

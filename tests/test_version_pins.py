"""The image is built from EXACT versions so every rebuild is reproducible. These checks
keep the pins honest: nothing floats on "@latest", and the Playwright MCP version is the
same everywhere it is named (the Dockerfile build, .mcp.json, and the isolated browser
server) — a mismatch would make runs fetch a different version than the one baked in."""
from __future__ import annotations

import json
import re
from pathlib import Path

from understudy import browser_server

ROOT = Path(__file__).resolve().parent.parent


def _dockerfile_arg(name: str) -> str:
    m = re.search(rf"^ARG {name}=(\S+)$", (ROOT / "Dockerfile").read_text(), re.M)
    assert m, f"Dockerfile must pin ARG {name}"
    return m.group(1)


def _code_lines(rel: str) -> list[str]:
    """Non-comment lines (comments may mention @latest when explaining the pin)."""
    if rel.endswith(".json"):  # only the real launch args, not the "//" notes
        return json.loads((ROOT / rel).read_text())["mcpServers"]["playwright"]["args"]
    return [ln for ln in (ROOT / rel).read_text().splitlines() if not ln.lstrip().startswith("#")]


def test_nothing_floats_on_latest():
    for rel in ("Dockerfile", ".mcp.json", "src/understudy/browser_server.py"):
        bad = [ln for ln in _code_lines(rel) if "@latest" in ln]
        assert not bad, f"{rel} still uses @latest: {bad}"


def test_playwright_mcp_pin_matches_everywhere():
    ver = _dockerfile_arg("PLAYWRIGHT_MCP_VERSION")
    assert re.fullmatch(r"\d+\.\d+\.\d+", ver)
    pkg = f"@playwright/mcp@{ver}"
    assert browser_server.PLAYWRIGHT_MCP_PACKAGE == pkg
    args = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]["playwright"]["args"]
    assert pkg in args


def test_claude_code_and_pip_are_pinned():
    assert re.fullmatch(r"\d+\.\d+\.\d+", _dockerfile_arg("CLAUDE_CODE_VERSION"))
    assert re.fullmatch(r"\d+(\.\d+)+", _dockerfile_arg("PIP_VERSION"))


def test_constraints_pin_every_runtime_requirement():
    """Every package requirements.txt names must have an exact pin in constraints.txt."""
    pins = {}
    for line in (ROOT / "constraints.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            name, _, ver = line.partition("==")
            assert ver, f"constraints.txt line is not an exact pin: {line!r}"
            pins[name.lower().replace("_", "-")] = ver
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            name = re.split(r"[<>=!~\[ ]", line, maxsplit=1)[0].lower().replace("_", "-")
            assert name in pins, f"{name} has no exact pin in constraints.txt"

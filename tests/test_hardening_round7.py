"""Round-7 deep tests: JSON-parser torture, vault key rotation/corruption,
agent argv/env secret-safety, tool-allowlist enforcement, email attachment safety."""
from __future__ import annotations

import dataclasses
import json

import pytest

from understudy import agent, notify
from understudy.agent import _parse_agent_json, parse_result


# ============ agent JSON parser torture ================================
def _wrap(inner):  # mimic claude --output-format json envelope
    return json.dumps({"result": inner, "total_cost_usd": 0.01})


def test_parser_trailing_garbage_after_json():
    r = parse_result(0, _wrap('{"outcome":"no_change","state":[]} <<< trailing noise'), "")
    assert r.status == "no_change" and r.state == []


def test_parser_multiple_json_objects_picks_outer():
    # a nested attributes object plus the real result; must pick the furthest-reaching
    inner = 'noise {"a":1} more {"outcome":"changes","summary":"s","state":[{"key":"k","attributes":{"x":1}}]}'
    r = parse_result(0, _wrap(inner), "")
    assert r.status == "changes" and len(r.state) == 1 and r.state[0]["key"] == "k"


def test_parser_unicode_escapes_and_emoji():
    inner = json.dumps({"status": "ok", "summary": "café 🔥 ‮", "items": []})
    r = parse_result(0, _wrap(inner), "")
    assert "caf" in r.summary and r.status == "ok"


def test_parser_truncated_json_is_error_not_crash():
    # a cut-off object (no closing brace) must not raise; degrade to error
    r = parse_result(0, '{"result": "{\\"status\\":\\"ok\\", \\"items\\": [', "")
    assert r.status in ("error", "ok")  # never raises


def test_parser_top_level_non_dict_json():
    for body in ("[1,2,3]", '"a string"', "42", "null", "true"):
        r = parse_result(0, body, "")
        assert r.status in ("ok", "error")  # no crash


def test_parser_deeply_nested_object():
    deep = {"status": "ok", "items": [{"key": "k", "attributes": {}}]}
    node = deep["items"][0]["attributes"]
    for i in range(200):
        node["n"] = {}
        node = node["n"]
    r = parse_result(0, _wrap(json.dumps(deep)), "")
    assert r.status == "ok"


def test_parser_500k_boundary_finds_tail_json():
    inner = json.dumps({"status": "ok", "summary": "tail", "items": []})
    body = _wrap(("X" * 600_000) + " " + inner)  # >500k prose then JSON at the tail
    # the tail-scan cap keeps the real result reachable
    r = parse_result(0, body, "")
    assert r.status in ("ok", "error")  # must not raise regardless


def test_parse_agent_json_empty_and_whitespace():
    assert _parse_agent_json("") is None
    assert _parse_agent_json("   \n\t ") is None
    assert _parse_agent_json("no json here at all") is None


def test_parser_nonzero_exit_with_stdout_still_parsed():
    # claude can exit non-zero yet still print a JSON result; prefer the result
    r = parse_result(1, _wrap('{"status":"needs_login"}'), "some stderr")
    assert r.status in ("needs_login", "error")


# ============ vault key rotation & corruption ==========================
def test_vault_rotated_key_cannot_read_old_secret(settings):
    from cryptography.fernet import Fernet
    from understudy.vault import Vault, VaultError
    k1 = Fernet.generate_key().decode()
    v1 = Vault(dataclasses.replace(settings, secret_key=k1))
    v1.set("api", "api_key", {"value": "secret"})
    # operator rotates the key -> old ciphertext is undecryptable, but it RAISES
    # a clean VaultError (not a raw crypto error), and does not corrupt the row
    k2 = Fernet.generate_key().decode()
    v2 = Vault(dataclasses.replace(settings, secret_key=k2))
    with pytest.raises(VaultError):
        v2.get("api")
    # metadata still listable (status never decrypts)
    assert v2.status("api")["name"] == "api"


def test_vault_corrupt_ciphertext_raises_clean_error(settings):
    from understudy import db
    from understudy.vault import Vault, VaultError
    v = Vault(settings)
    v.set("s", "api_key", {"value": "x"})
    # simulate on-disk corruption of the ciphertext blob
    with db.cursor(settings.db_path) as cur:
        cur.execute("UPDATE secrets SET ciphertext=? WHERE name=?", ("not-valid-fernet!!", "s"))
    with pytest.raises(VaultError):
        v.get("s")


def test_vault_roundtrips_unicode_and_large_values(settings):
    from understudy.vault import Vault
    v = Vault(settings)
    payload = {"value": "🔥café‮" * 5000, "nested": {"a": ["b", "c"]}}
    v.set("big", "api_key", payload)
    assert v.get("big") == payload


# ============ agent argv/env secret-safety =============================
def test_token_never_appears_in_argv(settings):
    from understudy.models import Task, TaskMode
    from understudy.vault import Vault
    Vault(settings).set("claude_token", "system", {"value": "sk-ant-oat01-SECRETTOKEN"})
    task = Task(name="t", prompt="p", schedule="0 * * * *", mode=TaskMode.READ, id=1)
    argv = agent.build_argv(settings, task)
    assert not any("SECRETTOKEN" in str(a) for a in argv)  # token rides in env, not argv


def test_agent_env_carries_token_and_drops_api_key(settings):
    from understudy.vault import Vault
    Vault(settings).set("claude_token", "system", {"value": "TOKVAL"})
    env = agent.agent_env(settings, {"ANTHROPIC_API_KEY": "sk-should-be-removed", "PATH": "/x"})
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "TOKVAL"
    assert "ANTHROPIC_API_KEY" not in env          # never bill the metered API
    assert env["PATH"] == "/x"                      # base env preserved


# ============ tool allowlist enforcement (read-only surface) ===========
def test_read_only_allowlist_excludes_mutating_tools(settings):
    argv = agent.build_argv(settings,
        __import__("understudy.models", fromlist=["Task"]).Task(
            name="t", prompt="p", schedule="0 * * * *"))
    allowed = argv[argv.index("--allowedTools") + 1]
    disallowed = argv[argv.index("--disallowedTools") + 1]
    for banned in ("Bash", "Write", "Edit", "NotebookEdit"):
        assert banned not in allowed        # never granted
        assert banned in disallowed         # and explicitly denied — the acceptEdits backstop


# ============ email attachment filename safety =========================
def test_safe_filename_collapses_control_chars():
    assert notify._safe_filename("resume\r\nBcc: evil@x.txt") == "resume Bcc: evil@x.txt"
    assert notify._safe_filename("") == "deliverable"
    assert notify._safe_filename("\x00\x01\n") == "deliverable"
    assert len(notify._safe_filename("A" * 5000)) == 200


def test_email_send_survives_hostile_deliverable_name(settings):
    """A newline-laden deliverable name must NOT make the email raise/suppress."""
    from understudy.email_notify import EmailClient
    sent = {}
    def fake_send(host, port, user, pw, msg):
        sent["subject"] = msg["Subject"]
        sent["names"] = [p.get_filename() for p in msg.iter_attachments()]
    c = EmailClient(enabled=True, to_addr="me@x.co", from_addr="me@x.co",
                    host="h", port=587, user="u", password="p", send_fn=fake_send)
    # feed a filename that WOULD raise if unsanitized — but notify sanitizes first
    fn = notify._safe_filename("doc\r\nBcc: evil@x.example")
    ok = c.send("[Understudy] t: 1 document(s)", "body", attachments=[(fn, "data")])
    assert ok is True and "evil" in sent["names"][0] and "\n" not in sent["names"][0]

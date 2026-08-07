"""Tests for the encrypted secret vault.

The vault is the enforced half of the credential firewall: values encrypted at
rest, the key off the DB, a write-only surface, and plaintext handed back only
at point of use. These tests pin those invariants.
"""
from __future__ import annotations

import dataclasses

import pytest

from understudy import db
from understudy.vault import Vault, VaultError, _load_or_create_key


def test_roundtrip_encrypt_decrypt(settings):
    v = Vault(settings)
    token = v.encrypt("hunter2")
    assert token != "hunter2"          # actually encrypted, not stored raw
    assert v.decrypt(token) == "hunter2"


def test_set_and_get_value(settings):
    v = Vault(settings)
    v.set("ebay_login", "site_login", {"username": "me", "password": "s3cret"})
    assert v.get("ebay_login") == {"username": "me", "password": "s3cret"}


def test_ciphertext_is_not_plaintext_in_db(settings):
    """The stored blob must not contain the secret in the clear."""
    v = Vault(settings)
    v.set("ebay_login", "site_login", {"password": "s3cret-value"})
    with db.cursor(settings.db_path) as cur:
        row = cur.execute("SELECT ciphertext FROM secrets WHERE name=?", ("ebay_login",)).fetchone()
    assert "s3cret-value" not in row["ciphertext"]


def test_set_replaces_existing(settings):
    v = Vault(settings)
    v.set("api", "api_key", {"value": "first"})
    v.set("api", "api_key", {"value": "second"})
    assert v.get("api") == {"value": "second"}
    assert v.names() == ["api"]        # replaced, not duplicated


def test_get_missing_returns_none(settings):
    assert Vault(settings).get("nope") is None


def test_invalid_kind_rejected(settings):
    with pytest.raises(VaultError):
        Vault(settings).set("x", "not_a_kind", {"value": "y"})


def test_status_is_metadata_only(settings):
    """status() must never expose the plaintext — only display metadata."""
    v = Vault(settings)
    v.set("ebay_login", "site_login", {"password": "s3cret"}, meta={"label": "eBay"})
    st = v.status("ebay_login")
    assert st["name"] == "ebay_login"
    assert st["kind"] == "site_login"
    assert st["meta"] == {"label": "eBay"}
    assert st["is_set"] is True
    # the plaintext appears nowhere in the status dict
    assert "s3cret" not in str(st)


def test_status_missing_returns_none(settings):
    assert Vault(settings).status("nope") is None


def test_list_status_and_names(settings):
    v = Vault(settings)
    v.set("b", "api_key", {"value": "1"})
    v.set("a", "site_login", {"value": "2"})
    assert v.names() == ["a", "b"]
    listed = {r["name"] for r in v.list_status()}
    assert listed == {"a", "b"}


def test_exists_and_delete(settings):
    v = Vault(settings)
    v.set("gone", "api_key", {"value": "x"})
    assert v.exists("gone") is True
    v.delete("gone")
    assert v.exists("gone") is False
    assert v.get("gone") is None


def test_system_value_helper(settings):
    v = Vault(settings)
    v.set("claude_token", "system", {"value": "sk-ant-oat01-abc"})
    assert v.system_value("claude_token") == "sk-ant-oat01-abc"
    assert v.system_value("missing") == ""       # unset -> empty string


def test_key_persisted_to_file_on_first_run(settings):
    """With no env key, a .secret.key file is generated with 0600 perms."""
    # settings fixture has no secret_key set, so this hits the file path branch
    s = dataclasses.replace(settings, secret_key="")
    key1 = _load_or_create_key(s)
    assert s.secret_key_file.exists()
    assert (s.secret_key_file.stat().st_mode & 0o777) == 0o600
    # second load returns the same key (stable across restarts)
    assert _load_or_create_key(s) == key1


def test_env_key_takes_precedence_over_file(settings):
    from cryptography.fernet import Fernet
    envkey = Fernet.generate_key().decode("utf-8")
    s = dataclasses.replace(settings, secret_key=envkey)
    assert _load_or_create_key(s) == envkey.encode("utf-8")
    # no file written when env key is supplied
    assert not s.secret_key_file.exists()


def test_wrong_key_cannot_decrypt(settings):
    """A value written under one key is undecryptable under another."""
    from cryptography.fernet import Fernet
    k1 = Fernet.generate_key().decode("utf-8")
    k2 = Fernet.generate_key().decode("utf-8")
    v1 = Vault(dataclasses.replace(settings, secret_key=k1))
    v1.set("s", "api_key", {"value": "secret"})
    v2 = Vault(dataclasses.replace(settings, secret_key=k2))
    with pytest.raises(VaultError):
        v2.get("s")


def test_key_generation_is_atomic_exclusive(settings):
    # concurrent key creation must converge on ONE key, not clobber
    import dataclasses, threading
    from understudy.vault import _load_or_create_key
    s = dataclasses.replace(settings, secret_key="")
    s.secret_key_file.unlink(missing_ok=True)
    keys = []
    def gen(): keys.append(_load_or_create_key(s))
    ts = [threading.Thread(target=gen) for _ in range(5)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(set(keys)) == 1          # all processes got the SAME key
    assert keys[0] == s.secret_key_file.read_bytes().strip()

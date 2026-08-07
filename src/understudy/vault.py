"""Understudy — the encrypted secret vault.

Secrets you manage from the dashboard (site logins, SSH keys, API tokens, the
Claude/Slack tokens) live here — encrypted at rest, decrypted only at the moment
they're used, never rendered back to a page or a log, and never placed into the
agent's prompt. That's the credential firewall, enforced.

How it stays safe
-----------------
* **Encrypted at rest.** Values are stored as Fernet ciphertext in the `secrets`
  table. The DB alone is useless without the key.
* **Key lives outside the DB.** From `UNDERSTUDY_SECRET_KEY` (strongest — off the
  data volume) or a `.secret.key` file generated on first run (zero-setup).
* **Write-only surface.** `status()` / `list_status()` return metadata only.
  `get()` returns the plaintext and exists for exactly one purpose: handing a
  secret to its consumer (login-fill, ssh, Slack) at point of use.
* **Never logged.** The value is decrypted, used, and dropped.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from . import db
from .config import Settings
from .logging_setup import get_logger
from .models import now_utc

log = get_logger("vault")

VALID_KINDS = {"system", "site_login", "ssh_key", "api_key", "totp", "mcp"}


class VaultError(RuntimeError):
    pass


def _read_key_when_ready(path: Path) -> bytes:
    """Read the key file, waiting (bounded) for it to be non-empty.

    The create-winner makes the file with O_EXCL (empty) and writes the key a moment later.
    Any other booting process that reads in that window would get empty bytes → an invalid
    Fernet key → a crash on first boot. So a reader retries until the key has landed."""
    for _ in range(200):  # up to ~2s
        data = path.read_bytes().strip()
        if data:
            return data
        time.sleep(0.01)
    return path.read_bytes().strip()


def _load_or_create_key(settings: Settings) -> bytes:
    """Resolve the master key: env first, then a generated key file."""
    if settings.secret_key:
        return settings.secret_key.encode("utf-8")
    path: Path = settings.secret_key_file
    if path.exists():
        return _read_key_when_ready(path)   # may exist-but-empty mid-create (see below)
    # First run: generate and persist. Use an ATOMIC exclusive create so the three
    # container processes (scheduler/dashboard/slack) booting at once can't each
    # generate a *different* key — whoever wins writes it, the rest read theirs.
    key = Fernet.generate_key()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_key_when_ready(path)   # lost the race — wait for the winner's write
    with os.fdopen(fd, "wb") as f:
        f.write(key)
        f.flush()
        os.fsync(f.fileno())  # ensure the bytes are on disk before any loser reads them
    log.info("generated a new vault key at %s (keep it safe — it decrypts your secrets)", path)
    return key


class Vault:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db_path = settings.db_path
        try:
            self._fernet = Fernet(_load_or_create_key(settings))
        except (ValueError, TypeError) as exc:
            raise VaultError(f"invalid vault key: {exc}") from exc

    # --- crypto ----------------------------------------------------------
    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise VaultError("could not decrypt a secret — wrong key?") from exc

    # --- secret CRUD -----------------------------------------------------
    def set(self, name: str, kind: str, value: dict, meta: Optional[dict] = None) -> None:
        """Create or replace a secret. `value` is the sensitive payload (dict),
        `meta` is non-secret display info that's safe to show."""
        if kind not in VALID_KINDS:
            raise VaultError(f"unknown secret kind {kind!r}; expected one of {sorted(VALID_KINDS)}")
        ciphertext = self.encrypt(json.dumps(value))
        meta_json = json.dumps(meta or {})
        now = now_utc()
        with db.cursor(self.db_path) as cur:
            cur.execute(
                """INSERT INTO secrets(name, kind, ciphertext, meta, created_at, updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                       kind=excluded.kind, ciphertext=excluded.ciphertext,
                       meta=excluded.meta, updated_at=excluded.updated_at""",
                (name, kind, ciphertext, meta_json, now, now),
            )
        log.info("vault: stored secret name=%s kind=%s (value not logged)", name, kind)

    def get(self, name: str) -> Optional[dict]:
        """Return the decrypted value dict. POINT-OF-USE ONLY — never render/log."""
        with db.cursor(self.db_path) as cur:
            row = cur.execute("SELECT ciphertext FROM secrets WHERE name=?", (name,)).fetchone()
        if not row:
            return None
        return json.loads(self.decrypt(row["ciphertext"]))

    def status(self, name: str) -> Optional[dict]:
        """Non-secret metadata for one secret. Safe to render."""
        with db.cursor(self.db_path) as cur:
            row = cur.execute(
                "SELECT name, kind, meta, updated_at FROM secrets WHERE name=?", (name,)
            ).fetchone()
        if not row:
            return None
        return {"name": row["name"], "kind": row["kind"],
                "meta": json.loads(row["meta"]), "updated_at": row["updated_at"], "is_set": True}

    def list_status(self) -> list[dict]:
        with db.cursor(self.db_path) as cur:
            rows = cur.execute(
                "SELECT name, kind, meta, updated_at FROM secrets ORDER BY kind, name"
            ).fetchall()
        return [{"name": r["name"], "kind": r["kind"], "meta": json.loads(r["meta"]),
                 "updated_at": r["updated_at"], "is_set": True} for r in rows]

    def names(self) -> list[str]:
        with db.cursor(self.db_path) as cur:
            return [r["name"] for r in cur.execute("SELECT name FROM secrets ORDER BY name").fetchall()]

    def exists(self, name: str) -> bool:
        with db.cursor(self.db_path) as cur:
            return cur.execute("SELECT 1 FROM secrets WHERE name=?", (name,)).fetchone() is not None

    def delete(self, name: str) -> None:
        with db.cursor(self.db_path) as cur:
            cur.execute("DELETE FROM secrets WHERE name=?", (name,))

    # --- convenience for system tokens ----------------------------------
    def system_value(self, name: str, field: str = "value") -> str:
        """Fetch a system token stored as {"value": "..."}; '' if unset."""
        v = self.get(name)
        if not v:
            return ""
        return str(v.get(field, ""))

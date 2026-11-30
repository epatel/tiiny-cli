"""API keys for `tai serve`: named, optionally expiring, kept in tai's sqlite database.

Only a SHA-256 of each key is stored; the key itself is shown once, when it is made.
Keys are random (32 bytes), so a plain hash is enough: there is nothing to guess.
The server looks keys up per request, so adding or removing one needs no restart.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from tai.config import Env

UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")  # also a URL path segment: /_tai/keys/NAME
MASTER = "TAI_API_KEY"  # the name a request with the server's own key gets


class KeyProblem(ValueError):
    """A key that can't be made: a taken name, an unreadable expiry."""


@dataclass(frozen=True)
class Expiry:
    """When a key stops working: a Unix time, or None for never."""
    at: float | None = None

    @classmethod
    def parse(cls, text: str) -> Expiry:
        """'30d', '12h', '2w', '90m' from now; 'YYYY-MM-DD' = through that day (local time); 'never'."""
        text, now = text.strip().lower(), time.time()
        if text == "never":
            return cls()
        m = re.fullmatch(r"(\d+)\s*([mhdw])", text)
        if m:
            if int(m[1]) == 0:
                raise KeyProblem("an expiry must be in the future")
            return cls(now + int(m[1]) * UNITS[m[2]])
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise KeyProblem(f"can't read {text!r}: use e.g. 30d, 12h, 2w, 2026-12-31 or never") from None
        end = datetime.combine(day + timedelta(days=1), datetime.min.time()).timestamp()
        if end <= now:
            raise KeyProblem(f"{text} has already passed")
        return cls(end)

    @property
    def passed(self) -> bool:
        return self.at is not None and self.at <= time.time()


@dataclass(frozen=True)
class ApiKey:
    name: str
    created_at: float
    expires: Expiry
    last_used_at: float | None

    def as_json(self) -> dict:
        return {"name": self.name, "created_at": self.created_at, "expires_at": self.expires.at,
                "last_used_at": self.last_used_at}

    @classmethod
    def from_json(cls, d: dict) -> ApiKey:
        return cls(d["name"], d["created_at"], Expiry(d.get("expires_at")), d.get("last_used_at"))


@dataclass(frozen=True)
class Check:
    """Who a key belongs to, or why it was refused (``name`` is then None)."""
    name: str | None
    problem: str = ""


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class KeyRing:
    """The api_key table of a tai database (see db.py, migration 5)."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def add(self, name: str, expires: Expiry) -> str:
        """A new key for ``name``; returns the key (not stored, so not shown again)."""
        if not NAME.fullmatch(name) or name == MASTER:
            raise KeyProblem(f"a key name is 1-64 letters, digits, '.', '_' or '-' (and not {MASTER})")
        key = "tai_" + secrets.token_urlsafe(32)
        try:
            with self.conn:
                self.conn.execute("INSERT INTO api_key(name, digest, created_at, expires_at) VALUES (?,?,?,?)",
                                  (name, digest(key), time.time(), expires.at))
        except sqlite3.IntegrityError:
            raise KeyProblem(f"a key named {name!r} exists; remove it first (tai keys rm {name})") from None
        return key

    def remove(self, name: str) -> bool:
        with self.conn:
            return self.conn.execute("DELETE FROM api_key WHERE name = ?", (name,)).rowcount > 0

    def all(self) -> list[ApiKey]:
        rows = self.conn.execute("SELECT name, created_at, expires_at, last_used_at FROM api_key ORDER BY name")
        return [ApiKey(name, created, Expiry(expires), used) for name, created, expires, used in rows]

    def check(self, key: str) -> Check:
        """Whose key this is, noting its use; refused when unknown or expired."""
        row = self.conn.execute("SELECT name, expires_at FROM api_key WHERE digest = ?", (digest(key),)).fetchone()
        if row is None:
            return Check(None, "Missing or wrong API key.")
        name = row[0]
        if Expiry(row[1]).passed:
            return Check(None, f"API key {name!r} has expired.")
        try:
            with self.conn:
                self.conn.execute("UPDATE api_key SET last_used_at = ? WHERE name = ?", (time.time(), name))
        except sqlite3.OperationalError:  # locked by a `tai keys` in another process: not worth a refusal
            pass
        return Check(name)

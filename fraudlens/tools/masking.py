"""Case-scoped pseudonyms: real account keys never reach the LLM (spec §5.5 rule 3).

alias = "ACC-" + base32(HMAC-SHA256(secret, f"{case_id}:{account_key}"))[:4], extended to 6, 8, ...
characters if that prefix is already taken in the case. The mapping lives in `pseudonyms`
(0001_core.sql) and is unmasked only by the backend for authorised users.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from typing import Any

import psycopg

from fraudlens.config import Settings

PREFIX = "ACC-"
# Values that must never protect real data: the P0 Settings default and .env.example's.
DEV_SECRETS = frozenset({"", "dev-only-pseudonym-secret-change-me", "change-me"})


def require_pseudonym_secret(settings: Settings) -> str:
    """The pseudonym secret, refusing a known development value outside test mode."""
    secret = settings.pseudonym_secret
    if secret in DEV_SECRETS and settings.auth_mode != "test":
        raise RuntimeError(
            "FRAUDLENS_PSEUDONYM_SECRET is unset or a development placeholder; set a random "
            "secret in .env (only FRAUDLENS_AUTH_MODE=test accepts the default pseudonym secret)"
        )
    return secret


class Pseudonymizer:
    def __init__(self, conn: psycopg.Connection, case_id: int, secret: str):
        self._conn = conn
        self._case_id = int(case_id)
        self._secret = secret.encode()
        self._by_key: dict[str, str] = {}
        self._by_alias: dict[str, str] = {}

    def _digest(self, account_key: str) -> str:
        mac = hmac.new(self._secret, f"{self._case_id}:{account_key}".encode(), hashlib.sha256)
        return base64.b32encode(mac.digest()).decode().rstrip("=")

    def _remember(self, account_key: str, alias: str) -> str:
        self._by_key[account_key] = alias
        self._by_alias[alias] = account_key
        return alias

    def mask(self, account_key: str) -> str:
        if account_key in self._by_key:
            return self._by_key[account_key]
        row = self._conn.execute(
            "SELECT alias FROM pseudonyms WHERE case_id = %s AND account_key = %s",
            [self._case_id, account_key],
        ).fetchone()
        if row:
            return self._remember(account_key, row[0])
        digest = self._digest(account_key)
        for length in range(4, len(digest) + 1, 2):
            alias = PREFIX + digest[:length]
            inserted = self._conn.execute(
                "INSERT INTO pseudonyms (case_id, alias, account_key) VALUES (%s, %s, %s)"
                " ON CONFLICT DO NOTHING RETURNING alias",
                [self._case_id, alias, account_key],
            ).fetchone()
            if inserted:
                return self._remember(account_key, alias)
            # Either another caller just masked this key, or the alias belongs to another key.
            row = self._conn.execute(
                "SELECT alias FROM pseudonyms WHERE case_id = %s AND account_key = %s",
                [self._case_id, account_key],
            ).fetchone()
            if row:
                return self._remember(account_key, row[0])
        raise RuntimeError(f"no free alias for an account in case {self._case_id}")

    def mask_many(self, account_keys) -> dict[str, str]:
        """mask() for many keys with one lookup query (a tool result can carry 60 keys)."""
        wanted = [k for k in dict.fromkeys(account_keys) if k not in self._by_key]
        if wanted:
            for key, alias in self._conn.execute(
                "SELECT account_key, alias FROM pseudonyms"
                " WHERE case_id = %s AND account_key = ANY(%s)",
                [self._case_id, wanted],
            ).fetchall():
                self._remember(key, alias)
        new = [k for k in wanted if k not in self._by_key]
        if new:
            # One insert for the 4-character aliases; collisions fall back to mask() below.
            for key, alias in self._conn.execute(
                "INSERT INTO pseudonyms (case_id, alias, account_key)"
                " SELECT %s, a, k FROM unnest(%s::text[], %s::text[]) AS u(a, k)"
                " ON CONFLICT DO NOTHING RETURNING account_key, alias",
                [self._case_id, [PREFIX + self._digest(k)[:4] for k in new], new],
            ).fetchall():
                self._remember(key, alias)
        return {k: self.mask(k) for k in dict.fromkeys(account_keys)}

    def unmask(self, alias: str) -> str:
        if alias in self._by_alias:
            return self._by_alias[alias]
        row = self._conn.execute(
            "SELECT account_key FROM pseudonyms WHERE case_id = %s AND alias = %s",
            [self._case_id, alias],
        ).fetchone()
        if not row:
            raise KeyError(alias)
        self._remember(row[0], alias)
        return row[0]

    def mask_payload(self, obj: Any) -> Any:
        """Replace every account key known in this case, anywhere in obj (values, dict keys,
        inside longer strings). Call mask() on new keys first: unknown keys are not detected."""
        for key, alias in self._conn.execute(
            "SELECT account_key, alias FROM pseudonyms WHERE case_id = %s", [self._case_id]
        ).fetchall():
            self._remember(key, alias)
        if not self._by_key:
            return obj
        pattern = re.compile(
            "|".join(re.escape(k) for k in sorted(self._by_key, key=len, reverse=True))
        )

        def walk(value: Any) -> Any:
            if isinstance(value, str):
                return pattern.sub(lambda m: self._by_key[m.group(0)], value)
            if isinstance(value, dict):
                return {walk(k): walk(v) for k, v in value.items()}
            if isinstance(value, list | tuple):
                return [walk(v) for v in value]
            return value

        return walk(obj)

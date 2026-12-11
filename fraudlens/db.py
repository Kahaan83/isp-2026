"""Postgres access for app state (Supabase in the demo, plain Postgres + pgvector in CI)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

from fraudlens.config import get_settings


def connect(url: str | None = None, **kwargs) -> psycopg.Connection:
    """Open a connection to Settings.database_url (or url). Caller closes it."""
    return psycopg.connect(url or get_settings().database_url, **kwargs)


@contextmanager
def transaction(url: str | None = None) -> Iterator[psycopg.Connection]:
    """One connection, one transaction: commit on success, roll back on error, then close."""
    conn = connect(url)
    try:
        with conn.transaction():
            yield conn
    finally:
        conn.close()

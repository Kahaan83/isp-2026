"""Shared DuckDB helpers for the detection modules (memory and threads come from Settings)."""

from __future__ import annotations

from pathlib import Path

import duckdb

from fraudlens.config import get_settings


def connect() -> duckdb.DuckDBPyConnection:
    settings = get_settings()
    con = duckdb.connect()
    con.execute(f"SET memory_limit='{settings.duckdb_memory_limit}'")
    con.execute(f"SET threads={int(settings.duckdb_threads)}")
    tmp = Path(settings.work_dir) / "duckdb_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    con.execute(f"SET temp_directory='{tmp.as_posix()}'")
    return con


def sql_path(path: Path) -> str:
    """A path as a single-quoted SQL string literal."""
    return "'" + Path(path).as_posix().replace("'", "''") + "'"

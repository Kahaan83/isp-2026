"""Shared fixtures.

Database tests run against a throwaway pgvector Postgres started with testcontainers. The
migrations in supabase/migrations are applied once, in filename order (Supabase-only 9xxx_ files
skipped), into a template database; each test gets a fresh copy of it. Without Docker these
tests are skipped, not failed.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import psycopg
import pytest

from fraudlens.config import REPO

FIXTURE_DATA_DIR = REPO / "tests" / "fixtures" / "small"
MIGRATIONS = REPO / "supabase" / "migrations"
PG_IMAGE = "pgvector/pgvector:pg16"
TEMPLATE_DB = "fraudlens_template"
_db_counter = itertools.count()


def migration_files() -> list[Path]:
    return [p for p in sorted(MIGRATIONS.glob("*.sql")) if not p.name.startswith("9")]


def _docker_available() -> bool:
    try:
        import docker

        docker.from_env().ping()
        return True
    except Exception:
        return False


def _with_db(url: str, dbname: str) -> str:
    base, _, _ = url.rpartition("/")
    return f"{base}/{dbname}"


@pytest.fixture(scope="session")
def pg_server_url():
    """Admin URL of a session-wide Postgres whose template DB has every migration applied."""
    if not _docker_available():
        pytest.skip("Docker is not available: database tests need a pgvector testcontainer")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer(PG_IMAGE, driver=None) as container:
        admin_url = container.get_connection_url()
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {TEMPLATE_DB}")
        with psycopg.connect(_with_db(admin_url, TEMPLATE_DB), autocommit=True) as conn:
            for path in migration_files():
                conn.execute(path.read_text(encoding="utf-8"))
        yield admin_url


@pytest.fixture
def database_url(pg_server_url, monkeypatch):
    """URL of a fresh migrated database for one test; also set as FRAUDLENS_DATABASE_URL."""
    from fraudlens.config import get_settings

    name = f"t_{next(_db_counter)}"
    with psycopg.connect(pg_server_url, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name} TEMPLATE {TEMPLATE_DB}")
    url = _with_db(pg_server_url, name)
    monkeypatch.setenv("FRAUDLENS_DATABASE_URL", url)
    get_settings.cache_clear()
    yield url
    get_settings.cache_clear()
    with psycopg.connect(pg_server_url, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.fixture
def conn(database_url):
    with psycopg.connect(database_url, autocommit=True) as connection:
        yield connection


@pytest.fixture
def fixture_settings(monkeypatch):
    """Settings whose data_dir is the committed synthetic fixture (tests/fixtures/small)."""
    from fraudlens.config import get_settings

    monkeypatch.setenv("FRAUDLENS_DATA_DIR", str(FIXTURE_DATA_DIR))
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


def pytest_collection_modifyitems(config, items):
    """Live provider tests (real network, real keys) run only with RUN_LIVE=1."""
    import os

    if os.environ.get("RUN_LIVE") == "1":
        return
    skip = pytest.mark.skip(reason="live provider test: set RUN_LIVE=1 to run")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)

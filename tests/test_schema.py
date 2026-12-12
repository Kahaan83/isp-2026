import psycopg
import pytest

from fraudlens import db

CORE_TABLES = {
    "app_users",
    "model_versions",
    "rules",
    "alerts",
    "cases",
    "tool_calls",
    "reports",
    "decisions",
    "strs",
    "pseudonyms",
    "eval_runs",
    "eval_items",
    "demo_clock",
}


def test_all_core_tables_exist(conn):
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    ).fetchall()
    assert CORE_TABLES <= {r[0] for r in rows}


def test_role_check_rejects_unknown_role(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO app_users(email, role, display_name) VALUES ('x@y.in', 'boss', 'X')"
        )


def test_alert_transaction_id_unique(conn):
    insert = "INSERT INTO alerts(transaction_id, ts, score) VALUES ('tx1', now(), 0.9)"
    conn.execute(insert)
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert)


def test_demo_clock_is_a_single_row(conn):
    assert conn.execute("SELECT id, offset_seconds FROM demo_clock").fetchall() == [(1, 0)]
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO demo_clock(id) VALUES (2)")


def test_pseudonym_alias_unique_per_case(conn):
    conn.execute("INSERT INTO alerts(transaction_id, ts, score) VALUES ('tx1', now(), 0.9)")
    case_id = conn.execute(
        "INSERT INTO cases(alert_id, status) SELECT id, 'new' FROM alerts RETURNING id"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO pseudonyms(case_id, alias, account_key) VALUES (%s, 'ACC-0001', 'k1')",
        [case_id],
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(
            "INSERT INTO pseudonyms(case_id, alias, account_key) VALUES (%s, 'ACC-0002', 'k1')",
            [case_id],
        )


def test_db_transaction_commits_and_rolls_back(database_url):
    with db.transaction() as tx:
        tx.execute(
            "INSERT INTO rules(id, description, params, enabled) VALUES ('r1', 'd', '{}', true)"
        )
    with pytest.raises(RuntimeError):
        with db.transaction() as tx:
            tx.execute(
                "INSERT INTO rules(id, description, params, enabled) VALUES ('r2', 'd', '{}', true)"
            )
            raise RuntimeError("boom")
    with db.connect() as c:
        ids = [
            r[0]
            for r in c.execute(
                "SELECT id FROM rules WHERE id IN ('r1', 'r2') ORDER BY id"  # R1-R3 are seeded
            ).fetchall()
        ]
    assert ids == ["r1"]


def test_rls_enabled_on_every_public_table(conn):
    rows = conn.execute(
        "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'public' AND c.relkind = 'r' AND NOT c.relrowsecurity"
    ).fetchall()
    assert rows == []

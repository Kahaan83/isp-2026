import threading
from datetime import datetime
from decimal import Decimal

import psycopg
import pytest

from fraudlens.audit.log import GENESIS_HASH, append, verify_chain


def _append(conn, i: int, **overrides) -> int:
    fields = dict(
        actor="analyst@bank.in",
        actor_kind="user",
        action="case.transition",
        entity="case",
        entity_id=str(i),
        payload={"i": i, "to": "report_ready"},
    )
    fields.update(overrides)
    return append(conn, **fields)


def test_append_returns_id_and_links_to_genesis(conn):
    first = _append(conn, 1)
    second = _append(conn, 2)
    assert second > first
    rows = conn.execute("SELECT id, prev_hash, hash FROM audit_events ORDER BY id").fetchall()
    assert rows[0][1] == GENESIS_HASH
    assert rows[1][1] == rows[0][2]


def test_update_and_delete_rejected(conn):
    event_id = _append(conn, 1)
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("UPDATE audit_events SET actor = 'x' WHERE id = %s", [event_id])
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("DELETE FROM audit_events WHERE id = %s", [event_id])
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("TRUNCATE audit_events")


def test_bad_actor_kind_rejected(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        _append(conn, 1, actor_kind="robot")


def test_chain_verifies_after_100_appends(conn):
    for i in range(100):
        _append(
            conn, i, payload={"i": i, "at": datetime(2022, 9, 9, 12, 0), "amt": Decimal("1.50")}
        )
    result = verify_chain(conn)
    assert result.ok is True
    assert result.checked == 100
    assert result.first_bad_id is None


def test_payload_numbers_jsonb_rewrites_still_verify(conn):
    _append(conn, 1, payload={"big": 1e20, "small": 1e-7, "neg": -0.0, "nested": {"b": [1.5, 2]}})
    assert verify_chain(conn).ok is True


def test_empty_chain_verifies(conn):
    assert verify_chain(conn) == (True, 0, None)


def test_tamper_detected(conn):
    for i in range(100):
        _append(conn, i)
    conn.execute("ALTER TABLE audit_events DISABLE TRIGGER ALL")
    conn.execute(
        "UPDATE audit_events SET payload = jsonb_set(payload, '{to}', '\"closed\"') WHERE id = 50"
    )
    conn.execute("ALTER TABLE audit_events ENABLE TRIGGER ALL")
    result = verify_chain(conn)
    assert result.ok is False
    assert result.first_bad_id == 50
    assert result.checked == 50


def test_append_rolls_back_with_callers_transaction(conn):
    _append(conn, 1)
    with pytest.raises(RuntimeError):
        with conn.transaction():
            _append(conn, 2)
            raise RuntimeError("caller failed")
    _append(conn, 3)
    result = verify_chain(conn)
    assert result.ok is True
    assert result.checked == 2


def test_concurrent_appends_keep_chain(database_url, conn):
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            with psycopg.connect(database_url, autocommit=True) as own:
                for i in range(10):
                    _append(own, n * 100 + i, actor_kind="agent")
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    result = verify_chain(conn)
    assert result.ok is True
    assert result.checked == 100

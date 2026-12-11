"""Append-only, hash-chained audit log (spec §5.8).

Each row stores prev_hash and hash = sha256(prev_hash + canonical_json(row without hash)).
Appends are serialised with a transaction-scoped advisory lock, so ids and the chain agree.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, NamedTuple

import psycopg

GENESIS_HASH = "0" * 64
ADVISORY_LOCK_KEY = 42


class VerifyResult(NamedTuple):
    ok: bool
    checked: int
    first_bad_id: int | None


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _row_hash(prev_hash: str, row: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + canonical_json(row)).encode("utf-8")).hexdigest()


def _hashed_row(
    id_: int,
    ts: datetime,
    actor: str,
    actor_kind: str,
    action: str,
    entity: str,
    entity_id: str | None,
    payload: Any,
    prev_hash: str,
) -> dict[str, Any]:
    return {
        "id": id_,
        "ts": ts.astimezone(UTC).isoformat(),
        "actor": actor,
        "actor_kind": actor_kind,
        "action": action,
        "entity": entity,
        "entity_id": entity_id,
        "payload": payload,
        "prev_hash": prev_hash,
    }


def append(
    conn: psycopg.Connection,
    *,
    actor: str,
    actor_kind: str,
    action: str,
    entity: str,
    entity_id: str,
    payload: dict,
) -> int:
    """Append one event inside the caller's transaction (or a new one) and return its id."""
    # Hash exactly what Postgres stores: non-JSON values (datetimes, Decimals) become strings,
    # and jsonb's own number normalisation (1e20 -> 100000000000000000000) is applied first.
    payload_json = canonical_json(payload)
    with conn.transaction():
        stored_payload = conn.execute("SELECT %s::jsonb", [payload_json]).fetchone()[0]
        conn.execute("SELECT pg_advisory_xact_lock(%s)", [ADVISORY_LOCK_KEY])
        last = conn.execute("SELECT hash FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = last[0] if last else GENESIS_HASH
        id_, ts = conn.execute(
            "SELECT nextval(pg_get_serial_sequence('audit_events', 'id')), clock_timestamp()"
        ).fetchone()
        row = _hashed_row(
            id_, ts, actor, actor_kind, action, entity, entity_id, stored_payload, prev_hash
        )
        conn.execute(
            "INSERT INTO audit_events"
            " (id, ts, actor, actor_kind, action, entity, entity_id, payload, prev_hash, hash)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)",
            [
                id_,
                ts,
                actor,
                actor_kind,
                action,
                entity,
                entity_id,
                payload_json,
                prev_hash,
                _row_hash(prev_hash, row),
            ],
        )
    return id_


def verify_chain(conn: psycopg.Connection) -> VerifyResult:
    """Re-walk the chain in id order; report the first row whose links or hash do not hold."""
    expected_prev = GENESIS_HASH
    checked = 0
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, ts, actor, actor_kind, action, entity, entity_id, payload, prev_hash,"
            " hash FROM audit_events ORDER BY id"
        )
        for record in cur:
            *fields, stored_hash = record
            row = _hashed_row(*fields)
            checked += 1
            if row["prev_hash"] != expected_prev or _row_hash(expected_prev, row) != stored_hash:
                return VerifyResult(False, checked, record[0])
            expected_prev = stored_hash
    return VerifyResult(True, checked, None)

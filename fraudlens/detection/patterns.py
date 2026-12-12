"""Match the HI-Small laundering-pattern file to transactions (evaluation only).

The patterns file lists the transactions that make up each laundering attempt. It is used only
to group evaluation positives into typologies. It must never feed a feature, a rule, a model or
an evidence tool (see the label-free constraint in the plan).

Matching key (the file carries no transaction id): minute-truncated timestamp, canonical keys of
both endpoints, both amounts, both currencies and the payment format. A pattern row with more
than one candidate transaction is ``ambiguous`` and is not written; one with none is
``unmatched``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from fraudlens.identity import canonical_account_key, canonical_account_key_sql

TYPOLOGIES = (
    "FAN-OUT",
    "FAN-IN",
    "GATHER-SCATTER",
    "SCATTER-GATHER",
    "CYCLE",
    "RANDOM",
    "BIPARTITE",
    "STACK",
)

# Real headers carry suffixes ("FAN-OUT:  Max 16-degree Fan-Out"); only the name is the typology.
_BEGIN = re.compile(r"^BEGIN LAUNDERING ATTEMPT - (?P<name>[A-Z]+(?:-[A-Z]+)?)\b")
_END = re.compile(r"^END LAUNDERING ATTEMPT\b")
_TS_FORMAT = "%Y/%m/%d %H:%M"


@dataclass(frozen=True)
class PatternRow:
    attempt_id: int
    typology: str
    ts_minute: datetime
    sender_bank: str
    sender_account: str
    receiver_bank: str
    receiver_account: str
    amount_received: Decimal
    receiving_currency: str
    amount_paid: Decimal
    payment_currency: str
    payment_format: str


@dataclass(frozen=True)
class MatchReport:
    rows: int
    matched: int
    ambiguous: int
    unmatched: int
    by_typology: dict[str, dict[str, int]] = field(default_factory=dict)


def parse_patterns(path: Path) -> Iterator[PatternRow]:
    """Yield one PatternRow per transaction line; attempt ids count from 1 in file order."""
    attempt_id = 0
    typology: str | None = None
    with Path(path).open(encoding="utf-8") as handle:
        for number, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line:
                continue
            begin = _BEGIN.match(line)
            if begin:
                if typology is not None:
                    raise ValueError(f"line {number}: BEGIN inside an open attempt")
                typology = begin.group("name")
                if typology not in TYPOLOGIES:
                    raise ValueError(f"line {number}: unknown typology {typology!r}")
                attempt_id += 1
                continue
            if _END.match(line):
                if typology is None:
                    raise ValueError(f"line {number}: END without BEGIN")
                typology = None
                continue
            if typology is None:
                raise ValueError(f"line {number}: transaction line outside an attempt")
            fields = [part.strip() for part in line.split(",")]
            if len(fields) != 11:
                raise ValueError(f"line {number}: expected 11 fields, got {len(fields)}")
            (ts, s_bank, s_acct, r_bank, r_acct, amt_recv, ccy_recv, amt_paid, ccy_paid,
             fmt, _label) = fields
            yield PatternRow(
                attempt_id=attempt_id,
                typology=typology,
                ts_minute=datetime.strptime(ts, _TS_FORMAT),
                sender_bank=s_bank,
                sender_account=s_acct,
                receiver_bank=r_bank,
                receiver_account=r_acct,
                amount_received=Decimal(amt_recv),
                receiving_currency=ccy_recv,
                amount_paid=Decimal(amt_paid),
                payment_currency=ccy_paid,
                payment_format=fmt,
            )
    if typology is not None:
        raise ValueError("file ended inside an open attempt")


def _pattern_table(rows: list[PatternRow]) -> pa.Table:
    dec = pa.decimal128(19, 6)
    return pa.table(
        {
            "row_id": pa.array(range(len(rows)), pa.int64()),
            "attempt_id": pa.array([r.attempt_id for r in rows], pa.int64()),
            "typology": [r.typology for r in rows],
            "ts": pa.array([r.ts_minute for r in rows], pa.timestamp("us")),
            "sender_key": [canonical_account_key(r.sender_bank, r.sender_account) for r in rows],
            "receiver_key": [
                canonical_account_key(r.receiver_bank, r.receiver_account) for r in rows
            ],
            "amount_received": pa.array([r.amount_received for r in rows], dec),
            "receiving_currency": [r.receiving_currency for r in rows],
            "amount_paid": pa.array([r.amount_paid for r in rows], dec),
            "payment_currency": [r.payment_currency for r in rows],
            "payment_format": [r.payment_format for r in rows],
        }
    )


def match_patterns(patterns: Path, transactions: Path, out: Path) -> MatchReport:
    """Write ``pattern_membership.parquet`` to ``out`` and return the match counts."""
    rows = list(parse_patterns(patterns))
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)

    con = duckdb.connect()
    con.execute("SET threads=2")
    con.register("pat", _pattern_table(rows))
    tx_path = "'" + Path(transactions).as_posix().replace("'", "''") + "'"
    sender = canonical_account_key_sql("sender_bank_id", "sender_account_id")
    receiver = canonical_account_key_sql("receiver_bank_id", "receiver_account_id")
    # Only match-key columns are read: the label column is never touched.
    con.execute(
        f"""
        CREATE TEMP TABLE cand AS
        SELECT p.row_id, p.attempt_id, p.typology, t.transaction_id
        FROM pat p
        LEFT JOIN (
            SELECT transaction_id,
                   date_trunc('minute', "timestamp") AS ts,
                   {sender} AS sender_key,
                   {receiver} AS receiver_key,
                   amount_received, receiving_currency,
                   amount_paid, payment_currency, payment_format
            FROM read_parquet({tx_path})
        ) t
          ON t.ts = p.ts
         AND t.sender_key = p.sender_key
         AND t.receiver_key = p.receiver_key
         AND t.amount_received = p.amount_received
         AND t.receiving_currency = p.receiving_currency
         AND t.amount_paid = p.amount_paid
         AND t.payment_currency = p.payment_currency
         AND t.payment_format = p.payment_format
        """
    )
    con.execute(
        """
        CREATE TEMP TABLE per_row AS
        SELECT row_id, any_value(attempt_id) AS attempt_id, any_value(typology) AS typology,
               count(transaction_id) AS n, any_value(transaction_id) AS transaction_id
        FROM cand GROUP BY row_id
        """
    )
    membership = con.sql(
        "SELECT transaction_id, attempt_id, typology FROM per_row WHERE n = 1 "
        "ORDER BY attempt_id, row_id"
    ).to_arrow_table()
    pq.write_table(membership, out, compression="zstd")

    totals = con.execute(
        "SELECT count(*), count(*) FILTER (WHERE n = 1), count(*) FILTER (WHERE n > 1), "
        "count(*) FILTER (WHERE n = 0) FROM per_row"
    ).fetchall()[0]
    by_typology = {
        typ: {"rows": a, "matched": b, "ambiguous": c, "unmatched": d}
        for typ, a, b, c, d in con.execute(
            "SELECT typology, count(*), count(*) FILTER (WHERE n = 1), "
            "count(*) FILTER (WHERE n > 1), count(*) FILTER (WHERE n = 0) "
            "FROM per_row GROUP BY typology ORDER BY typology"
        ).fetchall()
    }
    con.close()
    return MatchReport(*totals, by_typology=by_typology)

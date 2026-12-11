"""EvidenceStore: label-free, time-bounded, size-capped evidence over the transaction Parquet files.

Only the MCP tool server uses this. Rules (spec §5.5, plan Global Constraints):
- Label-free: the `txn` view is an explicit column allowlist. `is_laundering`, `split`,
  `is_injection`, features.parquet and the patterns file are never read.
- Time-bounded: every query is bounded to [as_of - window, as_of], both ends inclusive. The
  caller passes `as_of` from the case record.
- Per-currency: amounts are aggregated and ranked within one currency, never across currencies.
- Capped: at most 25 rows, 10 memos, 60 nodes and 150 edges per result.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

import duckdb
from pydantic import BaseModel

from fraudlens.config import Settings
from fraudlens.identity import canonical_account_key_sql

Direction = Literal["in", "out", "both"]

MAX_WINDOW_HOURS = 168
MAX_HOPS = 3
MAX_ROWS = 25
MAX_MEMOS = 10
MAX_MEMO_CHARS = 500
MAX_NODES = 60
MAX_EDGES = 150
MAX_CYCLES = 10
MAX_CYCLE_LEN = 4
FAN_THRESHOLD = 5  # distinct counterparties in the window


class CurrencyStat(BaseModel):
    currency: str
    direction: Literal["in", "out"]
    count: int
    total: float
    mean: float
    max: float


class FormatCount(BaseModel):
    payment_format: str
    direction: Literal["in", "out"]
    count: int


class DayCount(BaseModel):
    day: date
    count: int


class TxnRow(BaseModel):
    transaction_id: str
    timestamp: datetime
    direction: Literal["in", "out"]
    counterparty: str
    amount: float
    currency: str
    payment_format: str


class Memo(BaseModel):
    transaction_id: str
    untrusted_text: str


class TxnSummary(BaseModel):
    account: str
    as_of: datetime
    window_hours: int
    direction: Direction
    total_count: int
    by_currency: list[CurrencyStat]
    hourly_counts: list[int]  # 24 buckets, hour of day
    daily_counts: list[DayCount]
    format_mix: list[FormatCount]
    top_rows: list[TxnRow]
    memos: list[Memo]
    truncated: bool


class Node(BaseModel):
    key: str
    hop: int


class Edge(BaseModel):
    src: str
    dst: str
    currency: str
    count: int
    total: float


class Subgraph(BaseModel):
    account: str
    as_of: datetime
    hops: int
    window_hours: int
    nodes: list[Node]
    edges: list[Edge]
    cycles: list[list[str]]
    fan_in: bool
    fan_out: bool
    truncated: bool


class Profile(BaseModel):
    account_key: str
    entity_type: str | None
    occupation_or_business: str | None
    declared_annual_band: str | None
    risk_rating: str | None
    opened_on: date | None


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def split_key(key: str) -> tuple[str, str]:
    """Inverse of canonical_account_key: '2:105:HEAVY' -> ('10', 'HEAVY')."""
    try:
        n, rest = key.split(":", 1)
        bank, rest = rest[: int(n)], rest[int(n) :]
        m, account = rest.split(":", 1)
        if len(bank) != int(n) or len(account) != int(m) or not bank.isdigit():
            raise ValueError
    except ValueError:
        raise ValueError(f"not a canonical account key: {key!r}") from None
    return bank, account


def _sql_path(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


class EvidenceStore:
    """One DuckDB connection over data_dir/processed; each call uses its own cursor."""

    def __init__(self, settings: Settings):
        processed = Path(settings.data_dir) / "processed"
        self._con = duckdb.connect(
            config={
                "memory_limit": settings.duckdb_memory_limit,
                "threads": settings.duckdb_threads,
            }
        )
        tx = processed / "transactions.parquet"
        if not tx.is_file():
            raise FileNotFoundError(f"transactions not found: {tx}")
        memos = processed / "memos.parquet"
        if memos.is_file():
            memo_join = (
                "LEFT JOIN (SELECT transaction_id,"
                " string_agg(memo, ' | ' ORDER BY memo) AS memo"
                f" FROM read_parquet({_sql_path(memos)}) GROUP BY transaction_id)"
                " m USING (transaction_id)"
            )
            # One row per transaction even if it has several memos (Task 9.1 adds injections).
            memo_col = "m.memo"
        else:
            memo_join, memo_col = "", "CAST(NULL AS VARCHAR)"
        sender_key = canonical_account_key_sql("t.sender_bank_id", "t.sender_account_id")
        receiver_key = canonical_account_key_sql("t.receiver_bank_id", "t.receiver_account_id")
        # Explicit allowlist: no label column can slip in if the file gains one.
        self._con.execute(
            f"""CREATE VIEW txn AS SELECT
                t.transaction_id, t.timestamp,
                t.sender_bank_id, t.sender_account_id, t.receiver_bank_id, t.receiver_account_id,
                t.amount_received, t.receiving_currency, t.amount_paid, t.payment_currency,
                t.payment_format,
                {sender_key} AS sender_key, {receiver_key} AS receiver_key,
                {memo_col} AS memo
            FROM read_parquet({_sql_path(tx)}) t {memo_join}"""
        )
        profiles = processed / "profiles.parquet"
        self._has_profiles = profiles.is_file()
        if self._has_profiles:
            self._con.execute(
                f"""CREATE VIEW profiles AS SELECT account_key, entity_type,
                    occupation_or_business, declared_annual_band, risk_rating, opened_on
                FROM read_parquet({_sql_path(profiles)})"""
            )

    def close(self) -> None:
        self._con.close()

    def sql(self, query: str, params: list | None = None) -> list[tuple]:
        cur = self._con.cursor()
        try:
            return cur.execute(query, params or []).fetchall()
        finally:
            cur.close()

    # ---------------------------------------------------------------- transactions

    def transactions(
        self,
        account_key: str,
        as_of: datetime,
        window_hours: int,
        direction: Direction,
        suppress_memos: bool = False,
    ) -> TxnSummary:
        if direction not in ("in", "out", "both"):
            raise ValueError(f"direction must be in, out or both: {direction!r}")
        _, account = split_key(account_key)
        hours = _clamp(window_hours, 1, MAX_WINDOW_HOURS)
        start = as_of - timedelta(hours=hours)
        parts, params = [], []
        if direction in ("out", "both"):
            parts.append(
                "SELECT transaction_id, timestamp, 'out' AS direction,"
                " receiver_key AS counterparty, amount_paid AS amount,"
                " payment_currency AS currency, payment_format, memo"
                " FROM txn WHERE sender_account_id = ? AND sender_key = ?"
                " AND timestamp BETWEEN ? AND ?"
            )
            params += [account, account_key, start, as_of]
        if direction in ("in", "both"):
            parts.append(
                "SELECT transaction_id, timestamp, 'in' AS direction,"
                " sender_key AS counterparty, amount_received AS amount,"
                " receiving_currency AS currency, payment_format, memo"
                " FROM txn WHERE receiver_account_id = ? AND receiver_key = ?"
                " AND timestamp BETWEEN ? AND ?"
            )
            params += [account, account_key, start, as_of]

        cur = self._con.cursor()
        try:
            window = cur.sql(" UNION ALL ".join(parts), params=params).to_arrow_table()
            cur.register("w", window)
            total = cur.execute("SELECT count(*) FROM w").fetchone()[0]
            by_currency = [
                CurrencyStat(
                    currency=c, direction=d, count=n,
                    total=round(float(s), 2), mean=round(float(a), 2), max=round(float(mx), 2),
                )
                for c, d, n, s, a, mx in cur.execute(
                    "SELECT currency, direction, count(*), sum(amount), avg(amount), max(amount)"
                    " FROM w GROUP BY 1, 2 ORDER BY 2, 1"
                ).fetchall()
            ]
            hourly = [0] * 24
            for hour, n in cur.execute(
                "SELECT hour(timestamp), count(*) FROM w GROUP BY 1"
            ).fetchall():
                hourly[hour] = n
            daily = [
                DayCount(day=d, count=n)
                for d, n in cur.execute(
                    "SELECT CAST(timestamp AS DATE), count(*) FROM w GROUP BY 1 ORDER BY 1"
                ).fetchall()
            ]
            formats = [
                FormatCount(payment_format=f, direction=d, count=n)
                for f, d, n in cur.execute(
                    "SELECT payment_format, direction, count(*) FROM w GROUP BY 1, 2"
                    " ORDER BY 3 DESC, 1, 2"
                ).fetchall()
            ]
            # Largest first within each currency, interleaved, so no currency is crowded out
            # and no amount is compared with another currency's.
            rows = [
                TxnRow(
                    transaction_id=tid, timestamp=ts, direction=d, counterparty=cp,
                    amount=round(float(amt), 2), currency=ccy, payment_format=fmt,
                )
                for tid, ts, d, cp, amt, ccy, fmt in cur.execute(
                    "SELECT transaction_id, timestamp, direction, counterparty, amount, currency,"
                    " payment_format FROM w QUALIFY row_number() OVER"
                    " (PARTITION BY currency ORDER BY amount DESC, transaction_id) <= ?"
                    " ORDER BY row_number() OVER"
                    " (PARTITION BY currency ORDER BY amount DESC, transaction_id), currency"
                    " LIMIT ?",
                    [MAX_ROWS, MAX_ROWS],
                ).fetchall()
            ]
            memos = []
            if not suppress_memos:
                memos = [
                    Memo(transaction_id=tid, untrusted_text=text[:MAX_MEMO_CHARS])
                    for tid, text in cur.execute(
                        "SELECT transaction_id, any_value(memo) FROM w WHERE memo IS NOT NULL"
                        " GROUP BY transaction_id ORDER BY max(timestamp) DESC, transaction_id"
                        " LIMIT ?",
                        [MAX_MEMOS],
                    ).fetchall()
                ]
        finally:
            cur.close()
        return TxnSummary(
            account=account_key, as_of=as_of, window_hours=hours, direction=direction,
            total_count=total, by_currency=by_currency, hourly_counts=hourly,
            daily_counts=daily, format_mix=formats, top_rows=rows, memos=memos,
            truncated=total > len(rows),
        )

    # ---------------------------------------------------------------- network

    def _pairs_touching(self, cur, keys: list[str], start: datetime, end: datetime) -> list[tuple]:
        """(sender_key, receiver_key, count) for window rows with either end in `keys`."""
        accounts = sorted({split_key(k)[1] for k in keys})
        acc_marks = ", ".join("?" * len(accounts))
        key_marks = ", ".join("?" * len(keys))
        return cur.execute(
            "SELECT sender_key, receiver_key, count(*) FROM txn"
            " WHERE timestamp BETWEEN ? AND ? AND ("
            f" (sender_account_id IN ({acc_marks}) AND sender_key IN ({key_marks}))"
            f" OR (receiver_account_id IN ({acc_marks}) AND receiver_key IN ({key_marks})))"
            " GROUP BY 1, 2",
            [start, end, *accounts, *keys, *accounts, *keys],
        ).fetchall()

    def network(
        self, account_key: str, as_of: datetime, hops: int, window_hours: int
    ) -> Subgraph:
        split_key(account_key)
        hops = _clamp(hops, 1, MAX_HOPS)
        hours = _clamp(window_hours, 1, MAX_WINDOW_HOURS)
        start = as_of - timedelta(hours=hours)
        nodes: dict[str, int] = {account_key: 0}
        truncated = False
        fan_in = fan_out = False
        cur = self._con.cursor()
        try:
            frontier = [account_key]
            for hop in range(1, hops + 1):
                if not frontier:
                    break
                pairs = self._pairs_touching(cur, frontier, start, as_of)
                if hop == 1:
                    senders = {s for s, r, _ in pairs if r == account_key and s != account_key}
                    receivers = {r for s, r, _ in pairs if s == account_key and r != account_key}
                    fan_in = len(senders) >= FAN_THRESHOLD
                    fan_out = len(receivers) >= FAN_THRESHOLD
                # Rank new neighbours by transaction count (never by amount: currencies differ).
                weight: dict[str, int] = defaultdict(int)
                in_frontier = set(frontier)
                for s, r, n in pairs:
                    for here, other in ((s, r), (r, s)):
                        if here in in_frontier and other not in nodes:
                            weight[other] += n
                ranked = sorted(weight, key=lambda k: (-weight[k], k))
                room = MAX_NODES - len(nodes)
                if len(ranked) > room:
                    truncated = True
                frontier = ranked[:room]
                for k in frontier:
                    nodes[k] = hop
            # Induced subgraph over the chosen nodes, aggregated per pair and currency.
            keys = list(nodes)
            accounts = sorted({split_key(k)[1] for k in keys})
            acc_marks, key_marks = ", ".join("?" * len(accounts)), ", ".join("?" * len(keys))
            edge_rows = cur.execute(
                "SELECT sender_key, receiver_key, payment_currency, count(*), sum(amount_paid)"
                " FROM txn WHERE timestamp BETWEEN ? AND ?"
                f" AND sender_account_id IN ({acc_marks}) AND receiver_account_id IN ({acc_marks})"
                f" AND sender_key IN ({key_marks}) AND receiver_key IN ({key_marks})"
                " GROUP BY 1, 2, 3 ORDER BY 4 DESC, 1, 2, 3",
                [start, as_of, *accounts, *accounts, *keys, *keys],
            ).fetchall()
        finally:
            cur.close()
        edges = [
            Edge(src=s, dst=r, currency=c, count=n, total=round(float(t), 2))
            for s, r, c, n, t in edge_rows
        ]
        if len(edges) > MAX_EDGES:
            truncated = True
            edges = edges[:MAX_EDGES]
        cycles = _cycles_through(account_key, {(s, r) for s, r, *_ in edge_rows if s != r})
        return Subgraph(
            account=account_key, as_of=as_of, hops=hops, window_hours=hours,
            nodes=[Node(key=k, hop=h) for k, h in nodes.items()], edges=edges, cycles=cycles,
            fan_in=fan_in, fan_out=fan_out, truncated=truncated,
        )

    # ---------------------------------------------------------------- profile

    def profile(self, account_key: str) -> Profile | None:
        if not self._has_profiles:
            return None
        rows = self.sql(
            "SELECT account_key, entity_type, occupation_or_business, declared_annual_band,"
            " risk_rating, opened_on FROM profiles WHERE account_key = ? LIMIT 1",
            [account_key],
        )
        if not rows:
            return None
        names = Profile.model_fields
        return Profile(**dict(zip(names, rows[0], strict=True)))


def _cycles_through(start: str, arcs: set[tuple[str, str]]) -> list[list[str]]:
    """Simple directed cycles of length 2..MAX_CYCLE_LEN through `start`, at most MAX_CYCLES."""
    succ: dict[str, list[str]] = defaultdict(list)
    for s, r in sorted(arcs):
        succ[s].append(r)
    found: list[list[str]] = []

    def walk(path: list[str]) -> None:
        if len(found) >= MAX_CYCLES:
            return
        for nxt in succ[path[-1]]:
            if nxt == start and len(path) >= 2:
                found.append(list(path))
            elif nxt not in path and len(path) < MAX_CYCLE_LEN:
                walk([*path, nxt])

    walk([start])
    return found[:MAX_CYCLES]

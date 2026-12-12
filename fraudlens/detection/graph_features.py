"""Leakage-safe daily graph features (Task 1.3).

For each day d the graph holds the distinct directed account pairs seen in ``[d - lookback, d)``
(midnight to midnight). A transaction on day d therefore sees only whole earlier days: edges of
day d itself never reach day d's snapshot. Self-transfers are not edges.

Per account in a snapshot:

* ``in_degree`` / ``out_degree``: distinct senders to / receivers from the account.
* ``fan_ratio``: ``in_degree / (in_degree + out_degree)``, in (0, 1]; near 1 is a collector.
* ``in_short_cycle``: the account lies on a directed cycle of length 2, 3 or 4.
* ``scc_size``: size of the account's strongly connected component (1 if on no cycle).
* ``cp_rule_share``: share of the account's counterparties (neighbours in either direction)
  that sent a transaction with a rule hit on a day before d. Needs ``rule_hits``; 0 without it.

Short-cycle membership uses closed walks: an account is on a simple cycle of length <= 4 iff the
diagonal of A^2, A^3 or A^4 is non-zero (A without self-loops), which is computed in row blocks
with scipy sparse algebra so a hub-heavy day stays within memory. ``networkx.simple_cycles(G,
length_bound=4)`` is the test oracle for that equivalence (tests/test_graph_features.py).

No label or split column is read or written.
"""

from __future__ import annotations

import shutil
import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from scipy import sparse
from scipy.sparse.csgraph import connected_components

from fraudlens.detection.duck import connect, sql_path
from fraudlens.identity import canonical_account_key_sql

GRAPH_COLUMNS = (
    "in_degree",
    "out_degree",
    "fan_ratio",
    "in_short_cycle",
    "scc_size",
    "cp_rule_share",
)
BLOCK_ROWS = 20_000


# ----------------------------------------------------------------- graph algorithms

def short_cycle_flags(src: np.ndarray, dst: np.ndarray, n: int) -> np.ndarray:
    """bool[n]: node lies on a directed cycle of length 2..4. Edges must be unique, no loops."""
    flags = np.zeros(n, dtype=bool)
    if len(src) == 0:
        return flags
    adj = sparse.csr_matrix((np.ones(len(src), dtype=np.int32), (src, dst)), shape=(n, n))
    # Cycles live inside strongly connected components: drop every other edge first.
    _, labels = connected_components(adj, directed=True, connection="strong")
    keep = labels[src] == labels[dst]
    if not keep.any():
        return flags
    adj = sparse.csr_matrix(
        (np.ones(int(keep.sum()), dtype=np.int32), (src[keep], dst[keep])), shape=(n, n)
    )
    adj_t = adj.T.tocsr()
    active = np.unique(np.concatenate([src[keep], dst[keep]]))
    for start in range(0, len(active), BLOCK_ROWS):
        rows = active[start : start + BLOCK_ROWS]
        a_rows = adj[rows]
        a2 = a_rows @ adj  # walks of length 2 from each row
        a2t = adj_t[rows] @ adj_t  # transposed: walks of length 2 into each row
        hit2 = np.asarray(a_rows.multiply(adj_t[rows]).sum(axis=1)).ravel() > 0
        hit3 = np.asarray(a2.multiply(adj_t[rows]).sum(axis=1)).ravel() > 0
        hit4 = np.asarray(a2.multiply(a2t).sum(axis=1)).ravel() > 0
        flags[rows] = hit2 | hit3 | hit4
    return flags


def scc_sizes(src: np.ndarray, dst: np.ndarray, n: int) -> np.ndarray:
    """int[n]: size of each node's strongly connected component."""
    if n == 0:
        return np.zeros(0, dtype=np.int64)
    adj = sparse.csr_matrix((np.ones(len(src), dtype=np.int8), (src, dst)), shape=(n, n))
    _, labels = connected_components(adj, directed=True, connection="strong")
    return np.bincount(labels)[labels]


# ------------------------------------------------------------------------- snapshots

def _day_features(con, day: date, lookback_days: int, has_hits: bool) -> pa.Table | None:
    lo = day - timedelta(days=lookback_days)
    con.execute("DROP TABLE IF EXISTS e")
    con.execute(
        f"""
        CREATE TEMP TABLE e AS
        SELECT DISTINCT sender_key AS s, receiver_key AS r FROM tx
        WHERE ts >= TIMESTAMP '{lo} 00:00:00' AND ts < TIMESTAMP '{day} 00:00:00'
          AND sender_key <> receiver_key
        """
    )
    if con.execute("SELECT count(*) FROM e").fetchall()[0][0] == 0:
        return None
    con.execute("DROP TABLE IF EXISTS nodes")
    con.execute(
        "CREATE TEMP TABLE nodes AS SELECT key, row_number() OVER () - 1 AS id FROM "
        "(SELECT s AS key FROM e UNION SELECT r FROM e)"
    )
    n = con.execute("SELECT count(*) FROM nodes").fetchall()[0][0]
    edges = con.execute(
        "SELECT a.id AS s, b.id AS r FROM e JOIN nodes a ON a.key = e.s JOIN nodes b ON b.key = e.r"
    ).fetchnumpy()
    src = np.asarray(edges["s"], dtype=np.int64)
    dst = np.asarray(edges["r"], dtype=np.int64)
    out_deg = np.bincount(src, minlength=n)
    in_deg = np.bincount(dst, minlength=n)
    total = in_deg + out_deg
    result = pa.table(
        {
            "id": pa.array(np.arange(n), pa.int64()),
            "in_degree": pa.array(in_deg, pa.int32()),
            "out_degree": pa.array(out_deg, pa.int32()),
            "fan_ratio": pa.array(in_deg / np.maximum(total, 1), pa.float64()),
            "in_short_cycle": pa.array(short_cycle_flags(src, dst, n), pa.bool_()),
            "scc_size": pa.array(scc_sizes(src, dst, n), pa.int32()),
        }
    )
    con.register("day_graph", result)
    if has_hits:
        share = f"""
            SELECT a, avg(CASE WHEN h.account_key IS NULL THEN 0.0 ELSE 1.0 END) AS share
            FROM (SELECT s AS a, r AS b FROM e UNION SELECT r, s FROM e) nb
            LEFT JOIN (
                SELECT DISTINCT account_key FROM hit_accounts
                WHERE ts < TIMESTAMP '{day} 00:00:00'
            ) h ON h.account_key = nb.b
            GROUP BY a
        """
    else:
        share = "SELECT key AS a, 0.0 AS share FROM nodes"
    table = con.sql(
        f"""
        SELECT DATE '{day}' AS day, n.key AS account_key, g.in_degree, g.out_degree, g.fan_ratio,
               g.in_short_cycle, g.scc_size, COALESCE(c.share, 0.0) AS cp_rule_share
        FROM nodes n
        JOIN day_graph g ON g.id = n.id
        LEFT JOIN ({share}) c ON c.a = n.key
        ORDER BY n.key
        """
    ).to_arrow_table()
    con.unregister("day_graph")
    return table


def build_daily_snapshots(
    transactions: Path,
    out: Path,
    lookback_days: int = 7,
    rule_hits: Path | None = None,
    work_dir: Path | None = None,
    verbose: bool = False,
) -> None:
    """Write ``graph_snapshots.parquet`` (day, account_key, six graph columns) to ``out``.

    One snapshot per day from the second data day to the last. ``rule_hits`` is an optional
    parquet(transaction_id, rule_ids) for all splits; it feeds ``cp_rule_share`` only.
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    parts = Path(work_dir or out.parent) / f"{out.stem}_parts"
    shutil.rmtree(parts, ignore_errors=True)
    parts.mkdir(parents=True)
    sender = canonical_account_key_sql("sender_bank_id", "sender_account_id")
    receiver = canonical_account_key_sql("receiver_bank_id", "receiver_account_id")
    con = connect()
    try:
        con.execute(
            f"""
            CREATE TEMP TABLE tx AS
            SELECT transaction_id, "timestamp" AS ts,
                   {sender} AS sender_key, {receiver} AS receiver_key
            FROM read_parquet({sql_path(transactions)})
            """
        )
        has_hits = rule_hits is not None
        if has_hits:
            con.execute(
                f"""
                CREATE TEMP TABLE hit_accounts AS
                SELECT t.sender_key AS account_key, t.ts
                FROM tx t JOIN read_parquet({sql_path(rule_hits)}) h USING (transaction_id)
                WHERE len(h.rule_ids) > 0
                """
            )
        first, last = con.execute(
            "SELECT min(ts)::DATE, max(ts)::DATE FROM tx"
        ).fetchall()[0]
        day = first + timedelta(days=1)
        written = 0
        while day <= last:
            started = time.time()
            table = _day_features(con, day, lookback_days, has_hits)
            if verbose:
                rows = 0 if table is None else table.num_rows
                print(f"{day}: {rows} accounts in {time.time() - started:.1f}s", flush=True)
            if table is not None:
                pq.write_table(table, parts / f"day_{day}.parquet", compression="zstd")
                written += 1
            day += timedelta(days=1)
        if written == 0:
            empty = pa.table(
                {
                    "day": pa.array([], pa.date32()),
                    "account_key": pa.array([], pa.string()),
                    "in_degree": pa.array([], pa.int32()),
                    "out_degree": pa.array([], pa.int32()),
                    "fan_ratio": pa.array([], pa.float64()),
                    "in_short_cycle": pa.array([], pa.bool_()),
                    "scc_size": pa.array([], pa.int32()),
                    "cp_rule_share": pa.array([], pa.float64()),
                }
            )
            pq.write_table(empty, out, compression="zstd")
        else:
            con.execute(
                f"COPY (SELECT * FROM read_parquet({sql_path(parts / '*.parquet')}) "
                f"ORDER BY day, account_key) TO {sql_path(out)} (FORMAT parquet, COMPRESSION zstd)"
            )
    finally:
        con.close()
        shutil.rmtree(parts, ignore_errors=True)


# --------------------------------------------------------------------------- attach

def attach_graph_features(
    features: Path,
    transactions: Path,
    snapshots: Path,
    out: Path,
    work_dir: Path | None = None,
) -> None:
    """Write ``features_graph.parquet``: all features plus sender_*/receiver_* graph columns.

    Joined on (transaction day, account key). An account missing from that day's snapshot, and
    every transaction on a day with no snapshot, gets 0 / false.
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    parts = Path(work_dir or out.parent) / f"{out.stem}_parts"
    shutil.rmtree(parts, ignore_errors=True)
    parts.mkdir(parents=True)
    sender = canonical_account_key_sql("sender_bank_id", "sender_account_id")
    receiver = canonical_account_key_sql("receiver_bank_id", "receiver_account_id")
    con = connect()
    try:
        con.execute(
            f"""
            CREATE TEMP TABLE keys AS
            SELECT transaction_id, "timestamp"::DATE AS day,
                   {sender} AS sender_key, {receiver} AS receiver_key
            FROM read_parquet({sql_path(transactions)})
            """
        )
        days = [
            r[0]
            for r in con.execute("SELECT DISTINCT day FROM keys ORDER BY day").fetchall()
        ]
        side = lambda p: ", ".join(  # noqa: E731
            f"COALESCE(g_{p}.{c}, {'false' if c == 'in_short_cycle' else '0'}) AS {p}_{c}"
            for c in GRAPH_COLUMNS
        )
        for day in days:
            con.execute("DROP TABLE IF EXISTS snap")
            con.execute(
                f"CREATE TEMP TABLE snap AS SELECT * EXCLUDE (day) FROM "
                f"read_parquet({sql_path(snapshots)}) WHERE day = DATE '{day}'"
            )
            con.execute(
                f"""
                COPY (
                    SELECT f.*, {side("sender")}, {side("receiver")}
                    FROM read_parquet({sql_path(features)}) f
                    JOIN keys k ON k.transaction_id = f.transaction_id AND k.day = DATE '{day}'
                    LEFT JOIN snap g_sender ON g_sender.account_key = k.sender_key
                    LEFT JOIN snap g_receiver ON g_receiver.account_key = k.receiver_key
                ) TO {sql_path(parts / f"day_{day}.parquet")} (FORMAT parquet, COMPRESSION zstd)
                """
            )
        con.execute(
            f"COPY (SELECT * FROM read_parquet({sql_path(parts / '*.parquet')})) "
            f"TO {sql_path(out)} (FORMAT parquet, COMPRESSION zstd)"
        )
    finally:
        con.close()
        shutil.rmtree(parts, ignore_errors=True)

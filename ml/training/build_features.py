"""Leakage-safe feature engineering and chronological splitting for FraudLens.

Design
------
* Every historical window is ``[t - window, t)`` evaluated per account with DuckDB
  RANGE window frames whose upper bound is ``1 microsecond PRECEDING``. RANGE frames
  treat equal timestamps as peers, so events sharing the scored transaction's
  timestamp are excluded and no order is ever invented between identical timestamps.
* Account identity is the canonical key from ``account_identity`` (bank ID leading
  zeroes removed, account number untouched). Keys are mapped to dense integer IDs
  only for processing; IDs are never output.
* Events are processed in account-hash buckets so memory stays bounded.
* History is built from (account, time, direction, counterparty, currency, amount)
  only. Labels are never read by the history stage.
* Nothing is fitted (no encoders, scalers or thresholds).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
from bisect import bisect_left
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))
from account_identity import (  # noqa: E402
    canonical_account_key,
    canonical_account_key_sql,
    normalized_bank_id_sql,
)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from fraudlens.config import get_settings  # noqa: E402

DATA = get_settings().data_dir
WORK = get_settings().work_dir
TRANSACTIONS = DATA / "processed" / "transactions.parquet"
FEATURES = DATA / "processed" / "features.parquet"
MANIFEST = ROOT / "docs" / "data" / "split_manifest.json"
EXPECTED_TRANSACTIONS = 5_078_345
EXPECTED_POSITIVES = 5_177

# Frozen half-open [start, end) intervals. The full-period EDA informed these
# boundaries (dense period vs. sparse label-shifted tail); they are fixed here and
# are never tuned on test or stress data.
SPLITS: tuple[tuple[str, str, str], ...] = (
    ("train", "2022-09-01 00:00:00", "2022-09-08 00:00:00"),
    ("validation", "2022-09-08 00:00:00", "2022-09-09 00:00:00"),
    ("primary_test", "2022-09-09 00:00:00", "2022-09-11 00:00:00"),
    ("tail_stress", "2022-09-11 00:00:00", "2022-09-19 00:00:00"),
)

METADATA_COLUMNS = ("transaction_id", "timestamp", "split", "is_laundering")
LOCAL_FEATURES = (
    "amount_paid",
    "amount_received",
    "log1p_amount_paid",
    "log1p_amount_received",
    "payment_currency",
    "receiving_currency",
    "payment_format",
    "hour_of_day",
    "day_of_week",
    "is_same_bank",
    "is_same_account",
    "is_cross_currency",
)
HISTORY_FEATURES = (
    "sender_out_count_1h",
    "sender_out_count_24h",
    "sender_in_count_1h",
    "sender_in_count_24h",
    "receiver_in_count_1h",
    "receiver_in_count_24h",
    "receiver_out_count_1h",
    "receiver_out_count_24h",
    "sender_distinct_receivers_24h",
    "receiver_distinct_senders_24h",
    "sender_secs_since_prev_out",
    "receiver_secs_since_prev_in",
    "sender_mean_paid_24h_same_ccy",
    "receiver_mean_received_24h_same_ccy",
)
PREDICTORS = LOCAL_FEATURES + HISTORY_FEATURES
OUTPUT_COLUMNS = METADATA_COLUMNS + PREDICTORS
DOUBLE_COLUMNS = (
    "amount_paid",
    "amount_received",
    "log1p_amount_paid",
    "log1p_amount_received",
    "sender_secs_since_prev_out",
    "receiver_secs_since_prev_in",
    "sender_mean_paid_24h_same_ccy",
    "receiver_mean_received_24h_same_ccy",
)
COUNT_COLUMNS = (
    "sender_out_count_1h",
    "sender_out_count_24h",
    "sender_in_count_1h",
    "sender_in_count_24h",
    "receiver_in_count_1h",
    "receiver_in_count_24h",
    "receiver_out_count_1h",
    "receiver_out_count_24h",
    "sender_distinct_receivers_24h",
    "receiver_distinct_senders_24h",
)
NULLABLE_HISTORY = (
    "sender_secs_since_prev_out",
    "receiver_secs_since_prev_in",
    "sender_mean_paid_24h_same_ccy",
    "receiver_mean_received_24h_same_ccy",
)
HOUR = timedelta(hours=1)
DAY = timedelta(hours=24)


# --------------------------------------------------------------------------- utils
def default_work_root() -> Path:
    """Temporary files go under the configured work dir (FRAUDLENS_WORK_DIR)."""
    WORK.mkdir(parents=True, exist_ok=True)
    return WORK


def sql_str(value: str | Path) -> str:
    return "'" + str(Path(value).as_posix() if isinstance(value, Path) else value).replace("'", "''") + "'"


def ts_literal(value: str | datetime) -> str:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return f"TIMESTAMP '{parsed.strftime('%Y-%m-%d %H:%M:%S.%f')}'"


def peak_working_set_mb() -> float | None:
    """Peak resident memory of this process (Windows only; None elsewhere)."""
    try:
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        ok = psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        )
        return round(counters.PeakWorkingSetSize / 2**20, 1) if ok else None
    except Exception:  # pragma: no cover - non-Windows
        return None


def dir_size_mb(path: Path) -> float:
    if not path.exists():
        return 0.0
    total = sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.is_dir() else path.stat().st_size
    return round(total / 2**20, 1)


def pilot_end(transactions: Path, target: int) -> tuple[str, int]:
    """Exclusive end for a contiguous early interval of at least ``target`` rows.

    The interval always ends after a complete timestamp group.
    """
    con = duckdb.connect()
    try:
        row = con.execute(
            f"""
            WITH g AS (
              SELECT timestamp AS ts, count(*) AS n FROM read_parquet({sql_str(transactions)})
              GROUP BY ts
            ), c AS (SELECT ts, sum(n) OVER (ORDER BY ts) AS cum FROM g)
            SELECT ts, cum FROM c WHERE cum >= {int(target)} ORDER BY ts LIMIT 1
            """
        ).fetchone()
    finally:
        con.close()
    if row is None:
        raise ValueError("Pilot target exceeds the number of transactions.")
    end = row[0] + timedelta(microseconds=1)
    return end.isoformat(sep=" "), int(row[1])


# ------------------------------------------------------------------------- pipeline
def build_features(
    transactions: Path,
    output: Path,
    work_dir: Path,
    *,
    ts_start: str | None = None,
    ts_end: str | None = None,
    buckets: int = 8,
    memory_limit: str = "2GB",
    threads: int = 2,
    expected_rows: int | None = None,
    expected_positives: int | None = None,
    audit_accounts: int = 0,
    keep_work: bool = False,
    log: Callable[[str], None] = lambda message: None,
) -> dict[str, Any]:
    """Build the feature table. ``output`` is written only after validation passes."""
    transactions, output, work = Path(transactions), Path(output), Path(work_dir)
    if buckets < 1:
        raise ValueError("buckets must be >= 1")
    if work.exists():
        shutil.rmtree(work)
    (work / "spill").mkdir(parents=True)
    staged = work / "features.staged.parquet"
    timings: dict[str, float] = {}
    started = time.perf_counter()

    con = duckdb.connect(str(work / "stage.duckdb"))
    con.execute(f"SET threads={int(threads)}")
    con.execute(f"SET memory_limit={sql_str(memory_limit)}")
    con.execute("SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory={sql_str(work / 'spill')}")

    def stage(name: str) -> Callable[[], None]:
        begin = time.perf_counter()

        def done() -> None:
            timings[name] = round(time.perf_counter() - begin, 2)
            log(f"  {name}: {timings[name]}s")

        return done

    try:
        # ---- 1. source rows (only the columns needed) and input validation ----
        done = stage("load_source")
        clauses = []
        if ts_start:
            clauses.append(f"timestamp >= {ts_literal(ts_start)}")
        if ts_end:
            clauses.append(f"timestamp < {ts_literal(ts_end)}")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        skey = canonical_account_key_sql("sender_bank_id", "sender_account_id")
        rkey = canonical_account_key_sql("receiver_bank_id", "receiver_account_id")
        sbank = normalized_bank_id_sql("sender_bank_id")
        rbank = normalized_bank_id_sql("receiver_bank_id")
        bad = con.execute(
            f"""
            SELECT count(*) FROM read_parquet({sql_str(transactions)}) {where}
            {'AND' if where else 'WHERE'} (NOT regexp_full_match(sender_bank_id, '[0-9]+')
               OR NOT regexp_full_match(receiver_bank_id, '[0-9]+'))
            """
        ).fetchone()[0]
        if bad:
            raise ValueError(f"{bad} rows have a non-digit bank ID; cannot canonicalise.")
        con.execute(
            f"""
            CREATE TABLE src AS
            SELECT transaction_id, timestamp AS ts, {skey} AS sk, {rkey} AS rk,
                   {sbank} AS sbn, {rbank} AS rbn,
                   CAST(amount_paid AS DOUBLE) AS amount_paid, payment_currency,
                   CAST(amount_received AS DOUBLE) AS amount_received, receiving_currency,
                   payment_format, is_laundering
            FROM read_parquet({sql_str(transactions)}) {where}
            """
        )
        n_src, n_pos, n_distinct_ids, n_null = con.execute(
            """
            SELECT count(*), coalesce(sum(is_laundering), 0), count(DISTINCT transaction_id),
                   count(*) FILTER (WHERE transaction_id IS NULL OR ts IS NULL OR sk IS NULL
                     OR rk IS NULL OR amount_paid IS NULL OR amount_received IS NULL
                     OR payment_currency IS NULL OR receiving_currency IS NULL
                     OR payment_format IS NULL OR is_laundering IS NULL)
            FROM src
            """
        ).fetchone()
        if n_src == 0:
            raise ValueError("No transactions selected.")
        if n_distinct_ids != n_src:
            raise ValueError(f"transaction_id is not unique ({n_src - n_distinct_ids} duplicates).")
        if n_null:
            raise ValueError(f"{n_null} rows have nulls in required columns.")
        outside = con.execute(
            "SELECT count(*) FROM src WHERE NOT ("
            + " OR ".join(
                f"(ts >= {ts_literal(a)} AND ts < {ts_literal(b)})" for _, a, b in SPLITS
            )
            + ")"
        ).fetchone()[0]
        if outside:
            raise ValueError(f"{outside} transactions fall outside every frozen split interval.")
        done()

        # ---- 2. dense integer account IDs from canonical keys ----
        done = stage("account_ids")
        con.execute(
            """
            CREATE TABLE acct AS
            SELECT key, CAST(row_number() OVER (ORDER BY key) - 1 AS INTEGER) AS acct_id
            FROM (SELECT sk AS key FROM src UNION SELECT rk FROM src)
            """
        )
        con.execute(
            """
            CREATE TABLE base AS
            SELECT CAST(row_number() OVER (ORDER BY s.transaction_id) AS BIGINT) AS rid,
                   s.transaction_id, s.ts, sa.acct_id AS s_id, ra.acct_id AS r_id,
                   s.sbn = s.rbn AS is_same_bank, s.sk = s.rk AS is_same_account,
                   s.amount_paid, s.payment_currency, s.amount_received,
                   s.receiving_currency, s.payment_format, s.is_laundering
            FROM src s JOIN acct sa ON s.sk = sa.key JOIN acct ra ON s.rk = ra.key
            """
        )
        n_base = con.execute("SELECT count(*) FROM base").fetchone()[0]
        if n_base != n_src:
            raise RuntimeError(f"Row count changed during identity join: {n_src} -> {n_base}")
        con.execute("DROP TABLE src")
        done()

        # ---- 3. event stream: label-free ----
        done = stage("event_stream")
        con.execute(
            """
            CREATE TABLE ev AS
            SELECT rid, CAST(0 AS TINYINT) AS dir, s_id AS acct, ts, r_id AS cp,
                   payment_currency AS ccy, amount_paid AS amt FROM base
            UNION ALL
            SELECT rid, CAST(1 AS TINYINT), r_id, ts, s_id, receiving_currency,
                   amount_received FROM base
            """
        )
        con.execute(
            "CREATE TABLE cnt(rid BIGINT, dir TINYINT, out_1h INTEGER, in_1h INTEGER,"
            " out_24h INTEGER, in_24h INTEGER)"
        )
        con.execute(
            "CREATE TABLE stat(rid BIGINT, dir TINYINT, distinct_cp_24h INTEGER,"
            " secs_since_prev DOUBLE, mean_amt_24h DOUBLE)"
        )
        done()

        # ---- 4. windowed history, one account-hash bucket at a time ----
        done = stage("history_windows")
        frame = lambda lo: (  # noqa: E731
            f"RANGE BETWEEN {lo} AND INTERVAL 1 MICROSECOND PRECEDING"
        )
        for bucket in range(buckets):
            con.execute(
                f"""
                INSERT INTO cnt
                SELECT rid, dir,
                  CAST(count(*) FILTER (WHERE dir = 0) OVER w1 AS INTEGER),
                  CAST(count(*) FILTER (WHERE dir = 1) OVER w1 AS INTEGER),
                  CAST(count(*) FILTER (WHERE dir = 0) OVER w24 AS INTEGER),
                  CAST(count(*) FILTER (WHERE dir = 1) OVER w24 AS INTEGER)
                FROM ev WHERE acct % {buckets} = {bucket}
                WINDOW
                  w1 AS (PARTITION BY acct ORDER BY ts {frame('INTERVAL 1 HOUR PRECEDING')}),
                  w24 AS (PARTITION BY acct ORDER BY ts {frame('INTERVAL 24 HOUR PRECEDING')})
                """
            )
            con.execute(
                f"""
                INSERT INTO stat
                SELECT rid, dir,
                  CAST(count(DISTINCT cp) OVER wd AS INTEGER),
                  epoch(ts) - epoch(max(ts) OVER wp),
                  avg(amt) OVER wm
                FROM ev WHERE acct % {buckets} = {bucket}
                WINDOW
                  wd AS (PARTITION BY acct, dir ORDER BY ts {frame('INTERVAL 24 HOUR PRECEDING')}),
                  wp AS (PARTITION BY acct, dir ORDER BY ts {frame('UNBOUNDED PRECEDING')}),
                  wm AS (PARTITION BY acct, dir, ccy ORDER BY ts {frame('INTERVAL 24 HOUR PRECEDING')})
                """
            )
            log(f"  bucket {bucket + 1}/{buckets} done")
        n_cnt, n_stat = con.execute(
            "SELECT (SELECT count(*) FROM cnt), (SELECT count(*) FROM stat)"
        ).fetchone()
        if n_cnt != 2 * n_base or n_stat != 2 * n_base:
            raise RuntimeError(f"History row counts wrong: cnt={n_cnt} stat={n_stat} base={n_base}")
        con.execute("DROP TABLE ev")
        done()

        # ---- 5. assemble final table straight into a staged Parquet file ----
        done = stage("assemble_write")
        split_case = "CASE " + " ".join(
            f"WHEN b.ts >= {ts_literal(a)} AND b.ts < {ts_literal(z)} THEN '{name}'"
            for name, a, z in SPLITS
        ) + " END"
        con.execute(
            f"""
            COPY (
              SELECT b.transaction_id, b.ts AS timestamp, {split_case} AS split,
                CAST(b.is_laundering AS INTEGER) AS is_laundering,
                b.amount_paid, b.amount_received,
                ln(1.0 + b.amount_paid) AS log1p_amount_paid,
                ln(1.0 + b.amount_received) AS log1p_amount_received,
                b.payment_currency, b.receiving_currency, b.payment_format,
                CAST(extract(hour FROM b.ts) AS TINYINT) AS hour_of_day,
                CAST(isodow(b.ts) - 1 AS TINYINT) AS day_of_week,
                b.is_same_bank, b.is_same_account,
                b.payment_currency <> b.receiving_currency AS is_cross_currency,
                cs.out_1h AS sender_out_count_1h, cs.out_24h AS sender_out_count_24h,
                cs.in_1h AS sender_in_count_1h, cs.in_24h AS sender_in_count_24h,
                cr.in_1h AS receiver_in_count_1h, cr.in_24h AS receiver_in_count_24h,
                cr.out_1h AS receiver_out_count_1h, cr.out_24h AS receiver_out_count_24h,
                ss.distinct_cp_24h AS sender_distinct_receivers_24h,
                sr.distinct_cp_24h AS receiver_distinct_senders_24h,
                ss.secs_since_prev AS sender_secs_since_prev_out,
                sr.secs_since_prev AS receiver_secs_since_prev_in,
                ss.mean_amt_24h AS sender_mean_paid_24h_same_ccy,
                sr.mean_amt_24h AS receiver_mean_received_24h_same_ccy
              FROM base b
              LEFT JOIN cnt cs ON cs.rid = b.rid AND cs.dir = 0
              LEFT JOIN cnt cr ON cr.rid = b.rid AND cr.dir = 1
              LEFT JOIN stat ss ON ss.rid = b.rid AND ss.dir = 0
              LEFT JOIN stat sr ON sr.rid = b.rid AND sr.dir = 1
              ORDER BY b.ts, b.transaction_id
            ) TO {sql_str(staged)} (FORMAT PARQUET, COMPRESSION ZSTD)
            """
        )
        done()

        # ---- 6. validation of the staged file ----
        done = stage("validate")
        report = validate_staged(
            con,
            staged,
            n_base,
            n_pos,
            expected_rows=expected_rows,
            expected_positives=expected_positives,
        )
        if audit_accounts:
            report["independent_audit"] = audit_against_reference(
                con, staged, audit_accounts
            )
        done()
        stage_db_mb = dir_size_mb(work / "stage.duckdb")
        staged_mb = dir_size_mb(staged)
    finally:
        con.close()

    output.parent.mkdir(parents=True, exist_ok=True)
    tmp_target = output.with_name(output.name + ".partial")
    shutil.copyfile(staged, tmp_target)
    tmp_target.replace(output)
    if not keep_work:
        shutil.rmtree(work, ignore_errors=True)
    return {
        "rows": n_base,
        "positives": int(n_pos),
        "output": str(output),
        "output_mb": dir_size_mb(output),
        "stage_db_mb": stage_db_mb,
        "staged_mb": staged_mb,
        "stage_timings_seconds": timings,
        "total_seconds": round(time.perf_counter() - started, 2),
        "peak_working_set_mb": peak_working_set_mb(),
        "validation": report,
        "buckets": buckets,
        "memory_limit": memory_limit,
        "threads": threads,
    }


def validate_staged(
    con: duckdb.DuckDBPyConnection,
    staged: Path,
    source_rows: int,
    source_positives: int,
    *,
    expected_rows: int | None,
    expected_positives: int | None,
) -> dict[str, Any]:
    """Raise AssertionError on any violated invariant; return the evidence."""
    f = f"read_parquet({sql_str(staged)})"
    scalar = lambda q: con.execute(q).fetchone()[0]  # noqa: E731
    checks: dict[str, Any] = {}
    cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {f}").fetchall()]
    assert tuple(cols) == OUTPUT_COLUMNS, f"unexpected schema: {cols}"
    checks["rows"] = scalar(f"SELECT count(*) FROM {f}")
    checks["positives"] = int(scalar(f"SELECT sum(is_laundering) FROM {f}"))
    checks["unique_transaction_ids"] = scalar(f"SELECT count(DISTINCT transaction_id) FROM {f}")
    assert checks["rows"] == source_rows, "row count differs from source"
    assert checks["positives"] == source_positives, "positive count differs from source"
    assert checks["unique_transaction_ids"] == checks["rows"], "duplicate transaction IDs"
    if expected_rows is not None:
        assert checks["rows"] == expected_rows, f"expected {expected_rows} rows"
    if expected_positives is not None:
        assert checks["positives"] == expected_positives, f"expected {expected_positives} positives"
    checks["null_split_rows"] = scalar(f"SELECT count(*) FROM {f} WHERE split IS NULL")
    assert checks["null_split_rows"] == 0
    # Non-overlap: every row has exactly one split by construction (CASE); verify the
    # data sit inside their declared half-open interval and intervals are disjoint.
    for name, a, z in SPLITS:
        out_of_range = scalar(
            f"SELECT count(*) FROM {f} WHERE split = '{name}' AND NOT "
            f"(timestamp >= {ts_literal(a)} AND timestamp < {ts_literal(z)})"
        )
        assert out_of_range == 0, f"split {name} contains rows outside its interval"
    ordered = [datetime.fromisoformat(a) for _, a, _ in SPLITS]
    ends = [datetime.fromisoformat(z) for _, _, z in SPLITS]
    assert all(ends[i] <= ordered[i + 1] for i in range(len(SPLITS) - 1)), "split intervals overlap"
    checks["nonfinite_values"] = scalar(
        f"SELECT count(*) FROM {f} WHERE "
        + " OR ".join(f"isinf({c}) OR isnan({c})" for c in DOUBLE_COLUMNS)
    )
    assert checks["nonfinite_values"] == 0, "inf/NaN present"
    checks["negative_or_null_counts"] = scalar(
        f"SELECT count(*) FROM {f} WHERE "
        + " OR ".join(f"{c} IS NULL OR {c} < 0" for c in COUNT_COLUMNS)
    )
    assert checks["negative_or_null_counts"] == 0, "counts must be non-null and >= 0"
    checks["nonpositive_elapsed_seconds"] = scalar(
        f"SELECT count(*) FROM {f} WHERE sender_secs_since_prev_out <= 0 "
        "OR receiver_secs_since_prev_in <= 0"
    )
    assert checks["nonpositive_elapsed_seconds"] == 0, "elapsed time must be strictly positive"
    day = 86400
    consistency = {
        "1h_exceeds_24h": f"sender_out_count_1h > sender_out_count_24h OR sender_in_count_1h > sender_in_count_24h "
        "OR receiver_in_count_1h > receiver_in_count_24h OR receiver_out_count_1h > receiver_out_count_24h",
        "distinct_exceeds_count": "sender_distinct_receivers_24h > sender_out_count_24h "
        "OR receiver_distinct_senders_24h > receiver_in_count_24h",
        "sender_elapsed_vs_count": f"(coalesce(sender_secs_since_prev_out <= {day}, false)) <> (sender_out_count_24h > 0)",
        "receiver_elapsed_vs_count": f"(coalesce(receiver_secs_since_prev_in <= {day}, false)) <> (receiver_in_count_24h > 0)",
        "distinct_zero_vs_count": "(sender_distinct_receivers_24h = 0) <> (sender_out_count_24h = 0) "
        "OR (receiver_distinct_senders_24h = 0) <> (receiver_in_count_24h = 0)",
        "mean_null_vs_count": "(sender_mean_paid_24h_same_ccy IS NOT NULL AND sender_out_count_24h = 0) "
        "OR (receiver_mean_received_24h_same_ccy IS NOT NULL AND receiver_in_count_24h = 0)",
        "currency_mean_nonpositive": "sender_mean_paid_24h_same_ccy <= 0 OR receiver_mean_received_24h_same_ccy <= 0",
    }
    checks["consistency_violations"] = {
        name: scalar(f"SELECT count(*) FROM {f} WHERE {cond}") for name, cond in consistency.items()
    }
    assert not any(checks["consistency_violations"].values()), checks["consistency_violations"]
    # Dataset-start truncation: the first timestamp has no observable history.
    checks["first_timestamp_rows_with_history"] = _first_group_with_history(con, f)
    assert checks["first_timestamp_rows_with_history"] == 0, "history before dataset start"
    return checks


def _first_group_with_history(con: duckdb.DuckDBPyConnection, f: str) -> int:
    cond = " OR ".join(f"{c} <> 0" for c in COUNT_COLUMNS)
    return con.execute(
        f"SELECT count(*) FROM {f} WHERE timestamp = (SELECT min(timestamp) FROM {f}) AND "
        f"(({cond}) OR sender_secs_since_prev_out IS NOT NULL OR receiver_secs_since_prev_in IS NOT NULL)"
    ).fetchone()[0]


# --------------------------------------------------- independent reference (tests/audit)
def reference_account_features(events: list[tuple], account: Any) -> dict[tuple, dict[str, Any]]:
    """Slow, obviously-correct per-account reference used by tests and the audit.

    ``events`` are all transactions touching ``account`` as tuples
    ``(rid, ts, sender, receiver, amount_paid, payment_currency, amount_received,
    receiving_currency)``. Returns ``{(rid, "out"|"in"): feature_dict}``.
    """
    # Event stream of this account: (ts, dir, counterparty, ccy, amount, rid)
    stream = []
    for rid, ts, sender, receiver, paid, pccy, received, rccy in events:
        if sender == account:
            stream.append((ts, 0, receiver, pccy, paid, rid))
        if receiver == account:
            stream.append((ts, 1, sender, rccy, received, rid))
    stream.sort(key=lambda e: e[0])
    times = [e[0] for e in stream]
    result: dict[tuple, dict[str, Any]] = {}
    for ts, direction, _cp, ccy, _amt, rid in stream:
        hi = bisect_left(times, ts)  # strictly earlier events only

        def window(width: timedelta) -> list[tuple]:
            lo = bisect_left(times, ts - width)  # inclusive lower bound
            return stream[lo:hi]

        w1, w24 = window(HOUR), window(DAY)
        same_dir = [e for e in w24 if e[1] == direction]
        prev = [e[0] for e in stream[:hi] if e[1] == direction]
        same_ccy = [e[4] for e in same_dir if e[3] == ccy]
        values = {
            "out_1h": sum(1 for e in w1 if e[1] == 0),
            "out_24h": sum(1 for e in w24 if e[1] == 0),
            "in_1h": sum(1 for e in w1 if e[1] == 1),
            "in_24h": sum(1 for e in w24 if e[1] == 1),
            "distinct_cp_24h": len({e[2] for e in same_dir}),
            "secs_since_prev": (ts - max(prev)).total_seconds() if prev else None,
            "mean_amt_24h": (sum(same_ccy) / len(same_ccy)) if same_ccy else None,
        }
        result[(rid, "out" if direction == 0 else "in")] = values
    return result


SENDER_MAP = {
    "sender_out_count_1h": "out_1h",
    "sender_out_count_24h": "out_24h",
    "sender_in_count_1h": "in_1h",
    "sender_in_count_24h": "in_24h",
    "sender_distinct_receivers_24h": "distinct_cp_24h",
    "sender_secs_since_prev_out": "secs_since_prev",
    "sender_mean_paid_24h_same_ccy": "mean_amt_24h",
}
RECEIVER_MAP = {
    "receiver_in_count_1h": "in_1h",
    "receiver_in_count_24h": "in_24h",
    "receiver_out_count_1h": "out_1h",
    "receiver_out_count_24h": "out_24h",
    "receiver_distinct_senders_24h": "distinct_cp_24h",
    "receiver_secs_since_prev_in": "secs_since_prev",
    "receiver_mean_received_24h_same_ccy": "mean_amt_24h",
}


def values_match(actual: Any, expected: Any) -> bool:
    if expected is None or actual is None:
        return expected is None and actual is None
    return abs(float(actual) - float(expected)) <= 1e-9 * max(1.0, abs(float(expected)))


def audit_against_reference(
    con: duckdb.DuckDBPyConnection, staged: Path, accounts: int, seed: int = 20220901
) -> dict[str, Any]:
    """Recompute features for a random sample of accounts with the slow reference."""
    import random

    candidates = [
        r[0]
        for r in con.execute(
            "SELECT acct FROM (SELECT s_id AS acct FROM base UNION ALL SELECT r_id FROM base)"
            " GROUP BY acct HAVING count(*) BETWEEN 20 AND 3000 ORDER BY acct"
        ).fetchall()
    ]
    sample = random.Random(seed).sample(candidates, min(accounts, len(candidates)))
    con.execute("CREATE OR REPLACE TEMP TABLE audit_acct(acct INTEGER)")
    con.executemany("INSERT INTO audit_acct VALUES (?)", [(a,) for a in sample])
    rows = con.execute(
        """
        SELECT b.rid, b.transaction_id, b.ts, b.s_id, b.r_id, b.amount_paid,
               b.payment_currency, b.amount_received, b.receiving_currency
        FROM base b WHERE b.s_id IN (SELECT acct FROM audit_acct)
           OR b.r_id IN (SELECT acct FROM audit_acct)
        """
    ).fetchall()
    by_account: dict[int, list[tuple]] = {a: [] for a in sample}
    tx_id: dict[int, str] = {}
    for rid, tid, ts, s, r, paid, pccy, rec, rccy in rows:
        tx_id[rid] = tid
        for a in {s, r}:
            if a in by_account:
                by_account[a].append((rid, ts, s, r, paid, pccy, rec, rccy))
    expected: dict[tuple[str, str], dict[str, Any]] = {}
    for account, events in by_account.items():
        for (rid, role), vals in reference_account_features(events, account).items():
            mapping = SENDER_MAP if role == "out" else RECEIVER_MAP
            expected[(tx_id[rid], role)] = {col: vals[key] for col, key in mapping.items()}
    ids = sorted({tid for tid, _ in expected})
    con.execute("CREATE OR REPLACE TEMP TABLE audit_ids(transaction_id VARCHAR)")
    con.executemany("INSERT INTO audit_ids VALUES (?)", [(i,) for i in ids])
    cols = list(SENDER_MAP) + list(RECEIVER_MAP)
    actual = con.execute(
        f"SELECT transaction_id, {', '.join(cols)} FROM read_parquet({sql_str(staged)})"
        " WHERE transaction_id IN (SELECT transaction_id FROM audit_ids)"
    ).fetchall()
    mismatches, compared = 0, 0
    for row in actual:
        record = dict(zip(["transaction_id"] + cols, row))
        for role, mapping in (("out", SENDER_MAP), ("in", RECEIVER_MAP)):
            exp = expected.get((record["transaction_id"], role))
            if exp is None:
                continue
            for col in mapping:
                compared += 1
                if not values_match(record[col], exp[col]):
                    mismatches += 1
    assert mismatches == 0, f"independent audit found {mismatches} mismatches"
    return {
        "accounts_audited": len(sample),
        "transactions_touched": len(ids),
        "values_compared": compared,
        "mismatches": mismatches,
    }


# --------------------------------------------------------------------------- manifest
def write_manifest(parquet: Path, manifest_path: Path, run: dict[str, Any]) -> dict[str, Any]:
    con = duckdb.connect()
    try:
        counts = {
            r[0]: r[1:]
            for r in con.execute(
                f"SELECT split, count(*), sum(is_laundering), min(timestamp), max(timestamp)"
                f" FROM read_parquet({sql_str(parquet)}) GROUP BY split"
            ).fetchall()
        }
    finally:
        con.close()
    splits = []
    for name, a, z in SPLITS:
        n, pos, lo, hi = counts[name]
        splits.append(
            {
                "name": name,
                "interval": "[start, end)",
                "start": a,
                "end": z,
                "transactions": int(n),
                "positives": int(pos),
                "prevalence": float(pos) / float(n),
                "first_timestamp": lo.isoformat(sep=" "),
                "last_timestamp": hi.isoformat(sep=" "),
            }
        )
    manifest = {
        "generated_by": "ml/training/build_features.py",
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "duckdb_version": duckdb.__version__,
        "source": "data/processed/transactions.parquet",
        "total_transactions": sum(s["transactions"] for s in splits),
        "total_positives": sum(s["positives"] for s in splits),
        "splits": splits,
        "rules": [
            "Splits are frozen half-open timestamp intervals.",
            "The full-period EDA informed these boundaries (dense Sep 1-10 vs. sparse, label-shifted Sep 11-18 tail); they are not tuned on any model result.",
            "tail_stress is never pooled with primary_test.",
            "primary_test and tail_stress are not used for model selection, feature selection or threshold tuning.",
            "Earlier transactions from previous splits may contribute to history; labels never do.",
        ],
        "run": {k: run[k] for k in ("total_seconds", "stage_timings_seconds", "peak_working_set_mb", "buckets", "memory_limit", "threads")},
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


# ------------------------------------------------------------------------------- CLI
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pilot", type=int, metavar="N", help="bounded early-interval pilot of ~N rows")
    mode.add_argument("--full", action="store_true", help="run the full pipeline and publish")
    parser.add_argument("--buckets", type=int, default=8)
    parser.add_argument("--audit-accounts", type=int, default=0)
    parser.add_argument("--work-dir", type=Path, default=default_work_root() / "FraudLens_features_work")
    args = parser.parse_args()

    log = lambda m: print(m, flush=True)  # noqa: E731
    if args.pilot:
        end, rows = pilot_end(TRANSACTIONS, args.pilot)
        log(f"Pilot interval: dataset start to {end} (exclusive), {rows:,} rows, complete timestamp groups")
        result = build_features(
            TRANSACTIONS,
            args.work_dir / "pilot_features.parquet",
            args.work_dir / "pilot",
            ts_end=end,
            buckets=args.buckets,
            audit_accounts=args.audit_accounts,
            log=log,
        )
        result["pilot_interval_end_exclusive"] = end
    else:
        result = build_features(
            TRANSACTIONS,
            FEATURES,
            args.work_dir / "full",
            buckets=args.buckets,
            expected_rows=EXPECTED_TRANSACTIONS,
            expected_positives=EXPECTED_POSITIVES,
            audit_accounts=args.audit_accounts,
            log=log,
        )
        result["manifest"] = write_manifest(FEATURES, MANIFEST, result)["splits"]
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

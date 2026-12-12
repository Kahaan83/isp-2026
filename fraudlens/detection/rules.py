"""Rules layer (Task 1.2): structuring (R1), velocity (R2) and round trip (R3).

Every rule looks only at events with timestamp strictly before the scored transaction's
(same-timestamp events are invisible, as in the Phase 008 features), and never reads
``is_laundering``. Thresholds are fitted on the train split without labels, aiming for each rule
to fire on at most 0.2% of train (``fit_rule_params``).

Rule definitions, for a scored transaction t from sender S to receiver R, amount A, currency C
(``payment_currency``, ``amount_paid``):

* R1 structuring: t's amount lies in ``[(1-band) * thr_C, thr_C)`` and S made at least
  ``min_sends`` earlier sends in currency C within ``window_hours`` before t, each in the same
  band. ``thr_C`` is per currency; the key ``"default"`` covers currencies without an entry.
* R2 velocity: ``sender_out_count_1h >= k1`` and
  ``sender_out_count_1h >= ratio * sender_out_count_24h / 24`` (Phase 008 features).
* R3 round trip: R sent to S within ``window_hours`` before t, in currency C, with an amount
  within ``tolerance`` (relative to A) of A. Self-transfers (S == R) never fire.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

import pyarrow as pa

from fraudlens.detection.duck import connect, sql_path
from fraudlens.identity import canonical_account_key_sql

R1_GRID = [m * 10.0**e for e in range(2, 8) for m in (1, 2, 2.5, 5)]


@dataclass(frozen=True)
class RuleSpec:
    id: str
    description: str
    params: dict = field(default_factory=dict)
    enabled: bool = True


DEFAULT_RULES: list[RuleSpec] = [
    RuleSpec(
        "R1",
        "Structuring: at least 3 sends in 24h, each just below the per-currency threshold",
        {"min_sends": 3, "band": 0.10, "window_hours": 24, "thresholds": {"default": 10000.0}},
    ),
    RuleSpec(
        "R2",
        "Velocity: a burst of sends in the last hour far above the sender's 24h average",
        {"k1": 10, "ratio": 3.0},
    ),
    RuleSpec(
        "R3",
        "Round trip: the receiver sent the sender a similar amount within 24h",
        {"tolerance": 0.05, "window_hours": 24},
    ),
]
RULE_IDS = tuple(r.id for r in DEFAULT_RULES)


def _load(con, transactions: Path, features: Path) -> None:
    """tx: every transaction (history for R1/R3). fe: split and burst counts. No label column."""
    sender = canonical_account_key_sql("sender_bank_id", "sender_account_id")
    receiver = canonical_account_key_sql("receiver_bank_id", "receiver_account_id")
    con.execute(
        f"""
        CREATE TEMP TABLE tx AS
        SELECT transaction_id, "timestamp" AS ts,
               {sender} AS sender_key, {receiver} AS receiver_key,
               payment_currency, CAST(amount_paid AS DOUBLE) AS amt
        FROM read_parquet({sql_path(transactions)})
        """
    )
    con.execute(
        f"""
        CREATE TEMP TABLE fe AS
        SELECT transaction_id, "timestamp" AS ts, split,
               sender_out_count_1h, sender_out_count_24h
        FROM read_parquet({sql_path(features)})
        """
    )


def _thresholds_table(thresholds: dict[str, float]) -> pa.Table:
    return pa.table(
        {"ccy": list(thresholds), "thr": pa.array(list(thresholds.values()), pa.float64())}
    )


def _r1_sql(params: dict, con) -> str:
    thresholds = dict(params["thresholds"])
    default = thresholds.pop("default", None)
    con.register("r1_thr", _thresholds_table(thresholds))
    if default is None:
        thr_expr = "r.thr"
    else:
        thr_expr = f"COALESCE(r.thr, {float(default)})"
    band, min_sends, window = float(params["band"]), int(params["min_sends"]), int(
        params["window_hours"]
    )
    return f"""
        WITH b AS (
            SELECT t.transaction_id, t.sender_key, t.payment_currency, t.ts, t.amt,
                   {thr_expr} AS thr
            FROM tx t LEFT JOIN r1_thr r ON r.ccy = t.payment_currency
        ), c AS (
            SELECT transaction_id,
                   (amt >= (1 - {band}) * thr AND amt < thr) AS inb,
                   count(*) FILTER (WHERE amt >= (1 - {band}) * thr AND amt < thr) OVER (
                       PARTITION BY sender_key, payment_currency ORDER BY ts
                       RANGE BETWEEN INTERVAL {window} HOUR PRECEDING
                                 AND INTERVAL 1 MICROSECOND PRECEDING) AS prior
            FROM b WHERE thr IS NOT NULL
        )
        SELECT transaction_id FROM c WHERE inb AND prior >= {min_sends}
    """


def _r2_sql(params: dict) -> str:
    k1, ratio = int(params["k1"]), float(params["ratio"])
    return f"""
        SELECT transaction_id FROM fe
        WHERE sender_out_count_1h >= {k1}
          AND sender_out_count_1h >= {ratio} * sender_out_count_24h / 24.0
    """


def _r3_sql(params: dict) -> str:
    tol, window = float(params["tolerance"]), int(params["window_hours"])
    return f"""
        SELECT DISTINCT a.transaction_id
        FROM tx a JOIN tx b
          ON b.sender_key = a.receiver_key AND b.receiver_key = a.sender_key
         AND b.payment_currency = a.payment_currency
         AND b.ts < a.ts AND b.ts >= a.ts - INTERVAL {window} HOUR
         AND abs(b.amt - a.amt) <= {tol} * a.amt
        WHERE a.sender_key <> a.receiver_key
    """


def evaluate_rules(
    transactions: Path, features: Path, rules: list[RuleSpec], split: str | None
) -> pa.Table:
    """Rule hits for every transaction of ``split`` (None: every split):
    Table(transaction_id, rule_ids list<string>).

    Transactions with no hit have an empty list. History for a rule is every earlier transaction,
    from any split, strictly before the scored one.
    """
    known = {r.id for r in DEFAULT_RULES}
    for rule in rules:
        if rule.id not in known:
            raise ValueError(f"unknown rule id {rule.id!r}")
    con = connect()
    try:
        _load(con, transactions, features)
        builders = {"R1": lambda p: _r1_sql(p, con), "R2": _r2_sql, "R3": _r3_sql}
        hit_tables = []
        for rule in rules:
            if not rule.enabled:
                continue
            con.execute(
                f"CREATE TEMP TABLE hit_{rule.id} AS {builders[rule.id](rule.params)}"
            )
            hit_tables.append(rule.id)
        if hit_tables:
            union = " UNION ALL ".join(
                f"SELECT transaction_id, '{rid}' AS rule_id FROM hit_{rid}" for rid in hit_tables
            )
        else:
            union = "SELECT NULL::VARCHAR AS transaction_id, NULL::VARCHAR AS rule_id WHERE false"
        where = "" if split is None else f"WHERE f.split = '{split.replace(chr(39), chr(39) * 2)}'"
        result = con.sql(
            f"""
            WITH hits AS ({union})
            SELECT f.transaction_id,
                   COALESCE(list(h.rule_id ORDER BY h.rule_id)
                            FILTER (WHERE h.rule_id IS NOT NULL), []::VARCHAR[]) AS rule_ids
            FROM fe f LEFT JOIN hits h ON h.transaction_id = f.transaction_id
            {where}
            GROUP BY f.transaction_id, f.ts
            ORDER BY f.ts, f.transaction_id
            """
        ).to_arrow_table()
    finally:
        con.close()
    return result


def fit_rule_params(
    transactions: Path,
    features: Path,
    split: str = "train",
    cap: float = 0.002,
    r2_ratio: float = 3.0,
) -> dict:
    """Fit thresholds on ``split`` (train) without labels so each rule fires on <= ``cap`` of it.

    Returns ``{"R1": params, "R2": params, "R3": params, "train_rows": n, "fire_rates": {...}}``.
    R1: per currency, the round-number threshold with the most fires among those within the cap.
    R2: the smallest ``k1`` meeting the cap for the fixed ``ratio``.
    R3: the largest tolerance in (5%, 2%, 1%, 0.5%, 0.1%) meeting the cap.
    """
    con = connect()
    try:
        _load(con, transactions, features)
        con.execute(
            f"CREATE TEMP TABLE trs AS SELECT tx.* FROM tx JOIN fe USING (transaction_id) "
            f"WHERE fe.split = '{split}'"
        )
        n_total = con.execute("SELECT count(*) FROM trs").fetchall()[0][0]
        if n_total == 0:
            raise ValueError(f"no transactions in split {split!r}")

        # R1: one window pass with a band count per grid threshold.
        band, min_sends, window = 0.10, 3, 24
        aggs, flags = [], []
        for i, g in enumerate(R1_GRID):
            aggs.append(
                f"count(*) FILTER (WHERE amt >= {(1 - band) * g} AND amt < {g}) OVER w AS p{i}"
            )
            flags.append(
                f"count(*) FILTER (WHERE amt >= {(1 - band) * g} AND amt < {g} AND p{i} >= "
                f"{min_sends}) AS f{i}"
            )
        rows = con.execute(
            f"""
            WITH w AS (
                SELECT payment_currency, amt, {", ".join(aggs)}
                FROM trs
                WINDOW w AS (PARTITION BY sender_key, payment_currency ORDER BY ts
                             RANGE BETWEEN INTERVAL {window} HOUR PRECEDING
                                       AND INTERVAL 1 MICROSECOND PRECEDING)
            )
            SELECT payment_currency, count(*) AS n, {", ".join(flags)}
            FROM w GROUP BY payment_currency ORDER BY payment_currency
            """
        ).fetchall()
        thresholds: dict[str, float] = {}
        r1_fires = 0
        for row in rows:
            ccy, n, fires = row[0], row[1], row[2:]
            ok = [(fires[i], R1_GRID[i]) for i in range(len(R1_GRID)) if fires[i] <= cap * n]
            best_fires, best_g = max(ok) if ok else (0, max(R1_GRID))
            thresholds[ccy] = best_g
            r1_fires += best_fires
        thresholds["default"] = 10000.0
        r1 = {"min_sends": min_sends, "band": band, "window_hours": window,
              "thresholds": thresholds}

        # R2: smallest k1 meeting the cap.
        hist = con.execute(
            f"""
            SELECT sender_out_count_1h, count(*) FROM fe
            WHERE split = '{split}'
              AND sender_out_count_1h >= {r2_ratio} * sender_out_count_24h / 24.0
            GROUP BY 1 ORDER BY 1 DESC
            """
        ).fetchall()
        k1, running, r2_fires = None, 0, 0
        for count_1h, n in hist:  # descending: running = fires if k1 = count_1h
            if running + n > cap * n_total:
                break
            running += n
            k1 = count_1h
            r2_fires = running
        k1 = max(2, k1 if k1 is not None else (hist[0][0] + 1 if hist else 2))
        r2 = {"k1": int(k1), "ratio": r2_ratio}

        # R3: smallest relative difference to any reverse transfer in the window.
        diffs = con.execute(
            """
            SELECT a.transaction_id, min(abs(b.amt - a.amt) / a.amt) AS rel
            FROM trs a JOIN tx b
              ON b.sender_key = a.receiver_key AND b.receiver_key = a.sender_key
             AND b.payment_currency = a.payment_currency
             AND b.ts < a.ts AND b.ts >= a.ts - INTERVAL 24 HOUR
            WHERE a.sender_key <> a.receiver_key AND a.amt > 0
            GROUP BY a.transaction_id
            """
        ).fetchall()
        rels = sorted(r[1] for r in diffs)
        tolerance, r3_fires = 0.001, 0
        for tol in (0.05, 0.02, 0.01, 0.005, 0.001):
            count = sum(1 for r in rels if r <= tol)
            if count <= cap * n_total:
                tolerance, r3_fires = tol, count
                break
        r3 = {"tolerance": tolerance, "window_hours": 24}
    finally:
        con.close()
    return {
        "R1": r1,
        "R2": r2,
        "R3": r3,
        "train_rows": n_total,
        "fire_counts": {"R1": r1_fires, "R2": r2_fires, "R3": r3_fires},
        "fire_rates": {
            "R1": r1_fires / n_total,
            "R2": r2_fires / n_total,
            "R3": r3_fires / n_total,
        },
        "cap": cap,
    }


def apply_fitted_params(fitted: dict, rules: list[RuleSpec] | None = None) -> list[RuleSpec]:
    """Rules with the fitted parameters swapped in."""
    return [replace(r, params=fitted[r.id]) for r in (rules or DEFAULT_RULES)]

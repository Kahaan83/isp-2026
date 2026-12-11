"""Synthetic-fixture tests for ml/training/build_features.py (stdlib unittest).

Run from the project root:
    .venv\\Scripts\\python.exe -m unittest discover -s ml/tests -v
"""

from __future__ import annotations

import math
import random
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import duckdb

TRAINING = Path(__file__).resolve().parents[1] / "training"
sys.path.insert(0, str(TRAINING))

import build_features as bf  # noqa: E402
from account_identity import canonical_account_key  # noqa: E402


def ts(text: str) -> datetime:
    return datetime.fromisoformat(text)


def tx(tid, when, sender, receiver, paid, pccy="USD", rec=None, rccy=None, fmt="ACH", label=0):
    """``sender``/``receiver`` are (bank_id, account_id) tuples."""
    return {
        "transaction_id": tid,
        "timestamp": ts(when) if isinstance(when, str) else when,
        "sender_bank_id": sender[0],
        "sender_account_id": sender[1],
        "receiver_bank_id": receiver[0],
        "receiver_account_id": receiver[1],
        "amount_received": paid if rec is None else rec,
        "receiving_currency": pccy if rccy is None else rccy,
        "amount_paid": paid,
        "payment_currency": pccy,
        "payment_format": fmt,
        "is_laundering": label,
    }


COLUMNS = [
    "transaction_id", "timestamp", "sender_bank_id", "sender_account_id",
    "receiver_bank_id", "receiver_account_id", "amount_received",
    "receiving_currency", "amount_paid", "payment_currency", "payment_format",
    "is_laundering",
]


def write_source(rows, path: Path) -> None:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t(transaction_id VARCHAR, timestamp TIMESTAMP, sender_bank_id VARCHAR,"
        " sender_account_id VARCHAR, receiver_bank_id VARCHAR, receiver_account_id VARCHAR,"
        " amount_received DECIMAL(19,6), receiving_currency VARCHAR, amount_paid DECIMAL(19,6),"
        " payment_currency VARCHAR, payment_format VARCHAR, is_laundering INTEGER)"
    )
    con.executemany(
        "INSERT INTO t VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [[row[c] for c in COLUMNS] for row in rows],
    )
    con.execute(f"COPY t TO {bf.sql_str(path)} (FORMAT PARQUET)")
    con.close()


class Workspace(unittest.TestCase):
    """Creates a scratch directory on D: (falls back to the CWD drive)."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="FraudLens_test_", dir=bf.default_work_root()))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    _counter = 0

    @classmethod
    def build(cls, rows, **kwargs):
        Workspace._counter += 1
        base = cls.root / f"run{Workspace._counter}"
        base.mkdir()
        source = base / "source.parquet"
        write_source(rows, source)
        kwargs.setdefault("buckets", 3)
        result = bf.build_features(source, base / "out.parquet", base / "work", **kwargs)
        con = duckdb.connect()
        cur = con.execute(f"SELECT * FROM read_parquet({bf.sql_str(base / 'out.parquet')})")
        names = [d[0] for d in cur.description]
        table = {r[0]: dict(zip(names, r)) for r in cur.fetchall()}
        con.close()
        return table, result

    def assertValue(self, actual, expected, label=""):
        if expected is None:
            self.assertIsNone(actual, label)
        elif isinstance(expected, float):
            self.assertIsNotNone(actual, label)
            self.assertAlmostEqual(actual, expected, places=6, msg=label)
        else:
            self.assertEqual(actual, expected, label)

    def assertRow(self, table, tid, **expected):
        for column, value in expected.items():
            self.assertValue(table[tid][column], value, f"{tid}.{column}")


A, A_ALIAS, A_OTHER = ("020", "A1"), ("20", "A1"), ("2", "0A1")  # last is a different account
B, C, D = ("030", "B1"), ("040", "C1"), ("050", "D1")
E, F, G = ("060", "E1"), ("070", "F1"), ("080", "G1")


def hand_rows():
    d2, d3 = "2022-09-02", "2022-09-03"
    rows = [
        tx("T01", f"{d2} 08:00", A, B, 100, label=0),
        tx("T02", f"{d2} 08:00", A_ALIAS, C, 200),
        tx("T03", f"{d2} 09:00", A, B, 50, label=1),
        tx("T04", f"{d2} 09:00", A, D, 70, "EUR"),
        tx("N01", f"{d2} 09:30", A_OTHER, B, 5),
        tx("T05", f"{d2} 10:00", A, B, 30),
        tx("T06", f"{d3} 08:00", A, C, 10),
        tx("T07", f"{d3} 08:01", A, B, 20),
        # self-transfer
        tx("S01", f"{d2} 12:00", E, E, 10),
        tx("S02", f"{d2} 12:30", E, B, 5),
        # multiple currencies
        tx("M01", f"{d2} 13:00", F, G, 100, "USD", 90, "EUR"),
        tx("M02", f"{d2} 13:30", F, G, 10, "EUR"),
        tx("M03", f"{d2} 14:00", F, G, 20, "USD"),
        # cold start at dataset start
        tx("C01", "2022-09-01 00:00", ("090", "X1"), ("100", "Y1"), 5),
        # duplicate source transactions (identical content, distinct IDs, same timestamp)
        tx("D1", "2022-09-04 10:00", ("110", "P2"), ("120", "Q2"), 100),
        tx("D2", "2022-09-04 10:00", ("110", "P2"), ("120", "Q2"), 100),
        tx("D3", "2022-09-04 10:01", ("110", "P2"), ("120", "Q2"), 100),
        # split boundaries; history crosses split boundaries
        tx("SB1", "2022-09-07 23:59", ("130", "Z1"), ("140", "Z2"), 1),
        tx("SB2", "2022-09-08 00:00", ("130", "Z1"), ("140", "Z2"), 1),
        tx("SB3", "2022-09-08 23:59", ("130", "Z1"), ("140", "Z2"), 1),
        tx("SB4", "2022-09-09 00:00", ("130", "Z1"), ("140", "Z2"), 1),
        tx("SB5", "2022-09-10 23:59", ("130", "Z1"), ("140", "Z2"), 1, label=1),
        tx("SB6", "2022-09-11 00:00", ("130", "Z1"), ("140", "Z2"), 1),
        tx("SB7", "2022-09-18 23:59", ("130", "Z1"), ("140", "Z2"), 1),
    ]
    return rows


class HandComputedFeatures(Workspace):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rows = hand_rows()
        cls.table, cls.result = cls.build(cls.rows)

    def test_row_and_label_preservation(self):
        self.assertEqual(len(self.table), len(self.rows))
        self.assertEqual({r["transaction_id"] for r in self.rows}, set(self.table))
        self.assertEqual(self.result["positives"], 2)
        self.assertEqual(self.table["T03"]["is_laundering"], 1)

    def test_identical_timestamps_and_bank_id_normalization(self):
        # T01 and T02 share a timestamp: neither sees the other (and '020' == '20').
        for tid in ("T01", "T02"):
            self.assertRow(self.table, tid, sender_out_count_1h=0, sender_out_count_24h=0,
                           sender_distinct_receivers_24h=0, sender_secs_since_prev_out=None,
                           sender_mean_paid_24h_same_ccy=None)
        # T03 sees both (alias account shares history); window boundary 08:00 inclusive.
        self.assertRow(self.table, "T03", sender_out_count_1h=2, sender_out_count_24h=2,
                       sender_in_count_1h=0, sender_distinct_receivers_24h=2,
                       sender_secs_since_prev_out=3600.0,
                       sender_mean_paid_24h_same_ccy=150.0)

    def test_same_timestamp_peer_with_different_currency(self):
        # T03 and T04 share 09:00; T04 does not see T03 and has no EUR history.
        self.assertRow(self.table, "T04", sender_out_count_1h=2, sender_out_count_24h=2,
                       sender_distinct_receivers_24h=2, sender_secs_since_prev_out=3600.0,
                       sender_mean_paid_24h_same_ccy=None, is_cross_currency=False,
                       is_same_bank=False, hour_of_day=9, day_of_week=4)

    def test_window_boundaries(self):
        self.assertRow(self.table, "T05", sender_out_count_1h=2, sender_out_count_24h=4,
                       sender_distinct_receivers_24h=3, sender_secs_since_prev_out=3600.0,
                       sender_mean_paid_24h_same_ccy=(100 + 200 + 50) / 3)
        # Exactly 24h later: the 08:00 events are still inside [t-24h, t).
        self.assertRow(self.table, "T06", sender_out_count_1h=0, sender_out_count_24h=5,
                       sender_distinct_receivers_24h=3, sender_secs_since_prev_out=79200.0,
                       sender_mean_paid_24h_same_ccy=95.0)
        # One minute later they fall out of the 24h window.
        self.assertRow(self.table, "T07", sender_out_count_1h=1, sender_out_count_24h=4,
                       sender_distinct_receivers_24h=3, sender_secs_since_prev_out=60.0,
                       sender_mean_paid_24h_same_ccy=30.0)

    def test_receiver_features(self):
        self.assertRow(self.table, "T03", receiver_in_count_1h=1, receiver_in_count_24h=1,
                       receiver_out_count_24h=0, receiver_distinct_senders_24h=1,
                       receiver_secs_since_prev_in=3600.0,
                       receiver_mean_received_24h_same_ccy=100.0)
        # B receives T03 (50), N01 (5), T05 (30) and S02 (5, from E) inside the 24h window.
        self.assertRow(self.table, "T07", receiver_in_count_1h=0, receiver_in_count_24h=4,
                       receiver_distinct_senders_24h=3, receiver_secs_since_prev_in=70260.0,
                       receiver_mean_received_24h_same_ccy=(50 + 5 + 30 + 5) / 4)
        self.assertRow(self.table, "T06", receiver_in_count_24h=1, receiver_distinct_senders_24h=1,
                       receiver_secs_since_prev_in=86400.0,
                       receiver_mean_received_24h_same_ccy=200.0)

    def test_similar_account_ids_are_distinct_accounts(self):
        # ('2','0A1') must not inherit history from ('20','A1') / ('020','A1').
        self.assertRow(self.table, "N01", sender_out_count_24h=0, sender_in_count_24h=0,
                       sender_secs_since_prev_out=None)

    def test_self_transfer(self):
        self.assertRow(self.table, "S01", is_same_account=True, is_same_bank=True,
                       sender_out_count_24h=0, sender_in_count_24h=0,
                       receiver_in_count_24h=0, receiver_out_count_24h=0)
        # The self-transfer counts as both an outgoing and an incoming event for E.
        self.assertRow(self.table, "S02", sender_out_count_1h=1, sender_in_count_1h=1,
                       sender_out_count_24h=1, sender_in_count_24h=1,
                       sender_distinct_receivers_24h=1, sender_secs_since_prev_out=1800.0,
                       sender_mean_paid_24h_same_ccy=10.0)

    def test_currency_specific_means_never_mix_currencies(self):
        self.assertRow(self.table, "M01", is_cross_currency=True, sender_out_count_24h=0)
        self.assertRow(self.table, "M02", sender_out_count_24h=1,
                       sender_mean_paid_24h_same_ccy=None,
                       receiver_in_count_24h=1, receiver_mean_received_24h_same_ccy=90.0)
        self.assertRow(self.table, "M03", sender_out_count_1h=2, sender_out_count_24h=2,
                       sender_mean_paid_24h_same_ccy=100.0, receiver_in_count_1h=2,
                       receiver_in_count_24h=2, receiver_mean_received_24h_same_ccy=None,
                       sender_secs_since_prev_out=1800.0)

    def test_cold_start(self):
        self.assertRow(self.table, "C01", sender_out_count_1h=0, sender_out_count_24h=0,
                       sender_in_count_1h=0, sender_in_count_24h=0, receiver_in_count_1h=0,
                       receiver_in_count_24h=0, receiver_out_count_1h=0, receiver_out_count_24h=0,
                       sender_distinct_receivers_24h=0, receiver_distinct_senders_24h=0,
                       sender_secs_since_prev_out=None, receiver_secs_since_prev_in=None,
                       sender_mean_paid_24h_same_ccy=None,
                       receiver_mean_received_24h_same_ccy=None)

    def test_duplicate_source_transactions(self):
        for tid in ("D1", "D2"):
            self.assertRow(self.table, tid, sender_out_count_1h=0, receiver_in_count_1h=0,
                           sender_secs_since_prev_out=None)
        self.assertRow(self.table, "D3", sender_out_count_1h=2, receiver_in_count_1h=2,
                       sender_distinct_receivers_24h=1, sender_secs_since_prev_out=60.0,
                       sender_mean_paid_24h_same_ccy=100.0)

    def test_split_boundaries_and_cross_split_history(self):
        expected = {
            "SB1": "train", "SB2": "validation", "SB3": "validation", "SB4": "primary_test",
            "SB5": "primary_test", "SB6": "tail_stress", "SB7": "tail_stress",
        }
        for tid, split in expected.items():
            self.assertEqual(self.table[tid]["split"], split, tid)
        # History from the train split contributes counts to the validation row ...
        self.assertRow(self.table, "SB2", sender_out_count_1h=1, sender_out_count_24h=1)
        # ... and 24h history spans validation -> primary_test (SB2 at 00:00 is inclusive).
        self.assertRow(self.table, "SB4", sender_out_count_24h=2)

    def test_local_features(self):
        row = self.table["M01"]
        self.assertAlmostEqual(row["log1p_amount_paid"], math.log1p(100.0), places=9)
        self.assertAlmostEqual(row["log1p_amount_received"], math.log1p(90.0), places=9)
        self.assertEqual((row["payment_currency"], row["receiving_currency"]), ("USD", "EUR"))
        self.assertEqual(self.table["T01"]["is_same_bank"], False)

    def test_output_schema_has_no_identifiers(self):
        self.assertEqual(tuple(next(iter(self.table.values()))), bf.OUTPUT_COLUMNS)
        banned = {"sender_bank_id", "sender_account_id", "receiver_bank_id", "receiver_account_id"}
        self.assertFalse(banned & set(bf.OUTPUT_COLUMNS))


def random_rows(seed: int, n: int = 360, start="2022-09-07 12:00", minutes=2400, extra_id=""):
    rnd = random.Random(seed)
    banks = {"1": ["1", "01", "001"], "2": ["2", "02"], "30": ["30", "030"], "4": ["4"]}
    accounts = [(b, a) for b in banks for a in ("a", "0a", "b9")]
    base = ts(start)
    rows = []
    for i in range(n):
        sb, sa = rnd.choice(accounts)
        rb, ra = rnd.choice(accounts)
        pccy, rccy = rnd.choice([("USD", "USD"), ("EUR", "EUR"), ("USD", "EUR")])
        rows.append(
            tx(
                f"R{extra_id}{i:04d}",
                base + timedelta(minutes=rnd.randrange(minutes)),
                (rnd.choice(banks[sb]), sa),
                (rnd.choice(banks[rb]), ra),
                round(rnd.uniform(1, 500), 2),
                pccy,
                round(rnd.uniform(1, 500), 2),
                rccy,
                label=int(rnd.random() < 0.05),
            )
        )
    return rows


def predictors(table, tids):
    return {tid: {c: table[tid][c] for c in bf.PREDICTORS} for tid in tids}


class BruteForceAgreement(Workspace):
    def test_random_fixture_matches_reference(self):
        rows = random_rows(7)
        table, _ = self.build(rows)
        # Reference works in canonical-account space (independent of the DuckDB SQL).
        key = lambda bank, acct: canonical_account_key(bank, acct)  # noqa: E731
        events = []
        for i, r in enumerate(rows):
            events.append((r["transaction_id"], r["timestamp"],
                           key(r["sender_bank_id"], r["sender_account_id"]),
                           key(r["receiver_bank_id"], r["receiver_account_id"]),
                           float(r["amount_paid"]), r["payment_currency"],
                           float(r["amount_received"]), r["receiving_currency"]))
        accounts = {e[2] for e in events} | {e[3] for e in events}
        compared = 0
        for account in accounts:
            mine = [e for e in events if account in (e[2], e[3])]
            for (tid, role), vals in bf.reference_account_features(mine, account).items():
                mapping = bf.SENDER_MAP if role == "out" else bf.RECEIVER_MAP
                for column, ref_key in mapping.items():
                    compared += 1
                    self.assertTrue(
                        bf.values_match(table[tid][column], vals[ref_key]),
                        f"{tid}.{column}: {table[tid][column]} != {vals[ref_key]}",
                    )
        self.assertGreater(compared, 4000)
        # Local features
        for r in rows:
            out = table[r["transaction_id"]]
            self.assertEqual(out["is_cross_currency"], r["payment_currency"] != r["receiving_currency"])
            self.assertEqual(out["is_same_account"],
                             key(r["sender_bank_id"], r["sender_account_id"])
                             == key(r["receiver_bank_id"], r["receiver_account_id"]))
            self.assertEqual(out["hour_of_day"], r["timestamp"].hour)
            self.assertEqual(out["day_of_week"], r["timestamp"].weekday())
            self.assertAlmostEqual(out["log1p_amount_paid"], math.log1p(r["amount_paid"]), places=8)

    def test_bucket_count_does_not_change_results(self):
        rows = random_rows(11, n=200)
        one, _ = self.build(rows, buckets=1)
        many, _ = self.build(rows, buckets=5)
        for tid in one:
            for column in bf.PREDICTORS:
                self.assertTrue(bf.values_match(one[tid][column], many[tid][column]) if
                                isinstance(one[tid][column], (int, float)) and
                                not isinstance(one[tid][column], bool) or one[tid][column] is None
                                else one[tid][column] == many[tid][column], f"{tid}.{column}")

    def test_independent_audit_runs_inside_pipeline(self):
        _, result = self.build(random_rows(3, n=250), audit_accounts=5)
        self.assertEqual(result["validation"]["independent_audit"]["mismatches"], 0)


class LeakageTests(Workspace):
    def assertSamePredictors(self, left, right, tids):
        for tid in tids:
            for column in bf.PREDICTORS:
                a, b = left[tid][column], right[tid][column]
                if isinstance(a, float) or isinstance(b, float):
                    self.assertTrue(bf.values_match(a, b), f"{tid}.{column}: {a} vs {b}")
                else:
                    self.assertEqual(a, b, f"{tid}.{column}")

    def test_changing_future_events_does_not_change_earlier_features(self):
        rows = random_rows(21)
        cutoff = ts("2022-09-08 10:00")
        mutated = [dict(r) for r in rows]
        rnd = random.Random(99)
        for r in mutated:
            if r["timestamp"] > cutoff:  # rewrite everything strictly after the cutoff
                r["sender_account_id"] = rnd.choice(["a", "0a", "b9", "zz"])
                r["amount_paid"] = round(rnd.uniform(1, 9999), 2)
                r["payment_currency"] = rnd.choice(["USD", "EUR", "GBP"])
                r["timestamp"] = r["timestamp"] + timedelta(minutes=rnd.randrange(1, 500))
        original, _ = self.build(rows)
        changed, _ = self.build(mutated)
        early = [r["transaction_id"] for r in rows if r["timestamp"] <= cutoff]
        self.assertGreater(len(early), 50)
        self.assertSamePredictors(original, changed, early)

    def test_adding_same_timestamp_events_does_not_change_scored_features(self):
        rows = random_rows(33)
        moment = ts("2022-09-08 06:30")
        rnd = random.Random(5)
        extra = []
        for i in range(60):
            sb, sa = rnd.choice([("1", "a"), ("2", "0a"), ("30", "b9")])
            rb, ra = rnd.choice([("1", "a"), ("4", "b9"), ("30", "a")])
            extra.append(tx(f"X{i:03d}", moment, (sb, sa), (rb, ra), 77.0, "USD"))
        original, _ = self.build(rows)
        expanded, _ = self.build(rows + extra)
        scored = [r["transaction_id"] for r in rows if r["timestamp"] <= moment]
        self.assertSamePredictors(original, expanded, scored)
        # ... but later rows do see the new events.
        later = [r["transaction_id"] for r in rows if r["timestamp"] > moment]
        differing = sum(
            1 for tid in later
            if any(original[tid][c] != expanded[tid][c] for c in bf.HISTORY_FEATURES)
        )
        self.assertGreater(differing, 0)

    def test_changing_labels_changes_no_predictor(self):
        rows = random_rows(44)
        flipped = [dict(r, is_laundering=1 - r["is_laundering"]) for r in rows]
        original, _ = self.build(rows)
        other, _ = self.build(flipped)
        self.assertSamePredictors(original, other, list(original))
        self.assertTrue(any(original[t]["is_laundering"] != other[t]["is_laundering"] for t in original))


class InputGuards(Workspace):
    def test_row_outside_frozen_splits_is_rejected(self):
        rows = [tx("O1", "2022-09-18 23:59", ("1", "a"), ("2", "b"), 1),
                tx("O2", "2022-09-19 00:00", ("1", "a"), ("2", "b"), 1)]
        with self.assertRaises(ValueError):
            self.build(rows)

    def test_duplicate_transaction_id_is_rejected(self):
        rows = [tx("DUP", "2022-09-02 10:00", ("1", "a"), ("2", "b"), 1),
                tx("DUP", "2022-09-02 10:01", ("1", "a"), ("2", "b"), 1)]
        with self.assertRaises(ValueError):
            self.build(rows)

    def test_non_digit_bank_id_is_rejected(self):
        rows = [tx("B1", "2022-09-02 10:00", ("x1", "a"), ("2", "b"), 1)]
        with self.assertRaises(ValueError):
            self.build(rows)

    def test_expected_count_mismatch_blocks_publication(self):
        rows = random_rows(1, n=40)
        base = self.root / "guard"
        base.mkdir(exist_ok=True)
        source = base / "s.parquet"
        write_source(rows, source)
        with self.assertRaises(AssertionError):
            bf.build_features(source, base / "o.parquet", base / "w", expected_rows=41)
        self.assertFalse((base / "o.parquet").exists())

    def test_pilot_interval_ends_on_complete_timestamp_group(self):
        rows = random_rows(2, n=300, minutes=120)
        base = self.root / "pilot"
        base.mkdir(exist_ok=True)
        source = base / "s.parquet"
        write_source(rows, source)
        end, cumulative = bf.pilot_end(source, 100)
        last = ts(end) - timedelta(microseconds=1)
        inside = [r for r in rows if r["timestamp"] <= last]
        self.assertEqual(len(inside), cumulative)
        self.assertGreaterEqual(cumulative, 100)
        self.assertTrue(all(r["timestamp"] >= last for r in rows if r not in inside))


if __name__ == "__main__":
    unittest.main()

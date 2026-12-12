"""Task 1.2: structuring, velocity and round-trip rules, and their label-free fitting."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fraudlens.detection.rules import (
    DEFAULT_RULES,
    RuleSpec,
    apply_fitted_params,
    evaluate_rules,
    fit_rule_params,
)
from tests.conftest import FIXTURE_DATA_DIR

T0 = datetime(2022, 9, 5, 8, 0)
DEC = pa.decimal128(19, 6)


def write_dataset(tmp_path, rows, label_flip=False, drop_label=False):
    """rows: dicts with id, ts, s (sender), r (receiver), amt, ccy, split, c1, c24, label."""
    tx = {
        "transaction_id": [x["id"] for x in rows],
        "timestamp": pa.array([x["ts"] for x in rows], pa.timestamp("us")),
        "sender_bank_id": ["010"] * len(rows),
        "sender_account_id": [x["s"] for x in rows],
        "receiver_bank_id": ["010"] * len(rows),
        "receiver_account_id": [x["r"] for x in rows],
        "amount_received": pa.array([Decimal(str(x["amt"])) for x in rows], DEC),
        "receiving_currency": [x.get("ccy", "US Dollar") for x in rows],
        "amount_paid": pa.array([Decimal(str(x["amt"])) for x in rows], DEC),
        "payment_currency": [x.get("ccy", "US Dollar") for x in rows],
        "payment_format": ["ACH"] * len(rows),
    }
    fe = {
        "transaction_id": tx["transaction_id"],
        "timestamp": tx["timestamp"],
        "split": [x.get("split", "validation") for x in rows],
        "sender_out_count_1h": pa.array([x.get("c1", 0) for x in rows], pa.int32()),
        "sender_out_count_24h": pa.array([x.get("c24", 0) for x in rows], pa.int32()),
    }
    labels = [int(x.get("label", 0)) ^ int(label_flip) for x in rows]
    if not drop_label:
        tx["is_laundering"] = pa.array(labels, pa.int32())
        fe["is_laundering"] = pa.array(labels, pa.int32())
    tx_path, fe_path = tmp_path / "transactions.parquet", tmp_path / "features.parquet"
    pq.write_table(pa.table(tx), tx_path)
    pq.write_table(pa.table(fe), fe_path)
    return tx_path, fe_path


def row(i, minutes, s="A", r="B", amt=100, ccy="US Dollar", **kw):
    return {"id": f"t{i}", "ts": T0 + timedelta(minutes=minutes), "s": s, "r": r,
            "amt": amt, "ccy": ccy, **kw}


def hits(table):
    return {tid: ids for tid, ids in zip(table.column("transaction_id").to_pylist(),
                                         table.column("rule_ids").to_pylist(), strict=True)}


def only(rule_id, **params):
    spec = next(r for r in DEFAULT_RULES if r.id == rule_id)
    return [RuleSpec(spec.id, spec.description, {**spec.params, **params})]


R1 = only("R1", thresholds={"US Dollar": 10000.0, "Euro": 10000.0})


def test_r1_fires_on_three_sub_threshold_sends(tmp_path):
    rows = [row(i, 60 * i, amt=a, r=f"R{i}") for i, a in enumerate([9500, 9600, 9700, 9800])]
    tx, fe = write_dataset(tmp_path, rows)
    got = hits(evaluate_rules(tx, fe, R1, "validation"))
    # the 4th send has three earlier in-band sends; the 3rd has only two
    assert got == {"t0": [], "t1": [], "t2": [], "t3": ["R1"]}


def test_r1_ignores_other_currency(tmp_path):
    rows = [row(i, 60 * i, amt=9500 + i, ccy="Euro", r=f"R{i}") for i in range(3)]
    rows.append(row(3, 200, amt=9800, ccy="US Dollar", r="R3"))
    tx, fe = write_dataset(tmp_path, rows)
    assert hits(evaluate_rules(tx, fe, R1, "validation"))["t3"] == []


def test_r1_needs_amounts_inside_the_band_and_the_window(tmp_path):
    rows = [
        row(0, 0, amt=9500),
        row(1, 30, amt=9600),
        row(2, 60, amt=5000),  # far below the band: not a structuring send
        row(3, 90, amt=9800),  # only two in-band priors
        row(4, 24 * 60 + 40, amt=9900),  # priors at +0 and +30 are now older than 24h
    ]
    tx, fe = write_dataset(tmp_path, rows)
    assert all(v == [] for v in hits(evaluate_rules(tx, fe, R1, "validation")).values())


def test_r1_does_not_fire_at_or_above_threshold(tmp_path):
    rows = [row(i, 10 * i, amt=9500) for i in range(3)] + [row(3, 40, amt=10000)]
    tx, fe = write_dataset(tmp_path, rows)
    assert hits(evaluate_rules(tx, fe, R1, "validation"))["t3"] == []


def test_r1_same_timestamp_events_are_invisible(tmp_path):
    rows = [row(i, 0, amt=9500 + i, r=f"R{i}") for i in range(4)]  # all in one minute
    tx, fe = write_dataset(tmp_path, rows)
    assert all(v == [] for v in hits(evaluate_rules(tx, fe, R1, "validation")).values())


def test_r2_fires_on_burst(tmp_path):
    rows = [
        row(0, 0, c1=12, c24=14),  # 12 >= 10 and 12 >= 3 * 14 / 24
        row(1, 1, c1=12, c24=200),  # 12 < 3 * 200 / 24 = 25: steady heavy sender, not a burst
        row(2, 2, c1=9, c24=9),  # below k1
    ]
    tx, fe = write_dataset(tmp_path, rows)
    got = hits(evaluate_rules(tx, fe, only("R2"), "validation"))
    assert got == {"t0": ["R2"], "t1": [], "t2": []}


def test_r3_fires_on_return_within_24h(tmp_path):
    rows = [
        row(0, 0, s="B", r="A", amt=1000),
        row(1, 60, s="A", r="B", amt=1040),  # within 5% of 1000? |1040-1000| = 40 <= 0.05*1040
        row(2, 120, s="A", r="B", amt=1200),  # 200 off: no
    ]
    tx, fe = write_dataset(tmp_path, rows)
    got = hits(evaluate_rules(tx, fe, only("R3"), "validation"))
    assert got == {"t0": [], "t1": ["R3"], "t2": []}


def test_r3_ignores_future_return_and_other_currency_and_stale_return(tmp_path):
    rows = [
        row(0, 0, s="A", r="B", amt=1000),
        row(1, 60, s="B", r="A", amt=1000),  # the return comes after t0, so t0 has no hit
        row(2, 24 * 60 + 61, s="A", r="B", amt=1000),  # the t1 return is 24h + 1 min old
        row(3, 24 * 60 + 100, s="B", r="A", amt=1000, ccy="Euro"),
        row(4, 24 * 60 + 130, s="A", r="B", amt=1000, ccy="US Dollar"),  # Euro return: other ccy
    ]
    tx, fe = write_dataset(tmp_path, rows)
    got = hits(evaluate_rules(tx, fe, only("R3"), "validation"))
    assert got["t0"] == []  # future return
    assert got["t2"] == []  # stale
    assert got["t4"] == []  # other currency


def test_r3_same_timestamp_and_self_transfers_do_not_fire(tmp_path):
    rows = [
        row(0, 0, s="B", r="A", amt=1000),
        row(1, 0, s="A", r="B", amt=1000),  # same minute: invisible
        row(2, 10, s="A", r="A", amt=500),
        row(3, 20, s="A", r="A", amt=500),  # self-transfers never fire
    ]
    tx, fe = write_dataset(tmp_path, rows)
    assert all(v == [] for v in hits(evaluate_rules(tx, fe, only("R3"), "validation")).values())


def test_history_comes_from_every_split_but_only_requested_split_is_returned(tmp_path):
    rows = [row(i, 60 * i, amt=9500 + i, r=f"R{i}", split="train") for i in range(3)]
    rows.append(row(3, 200, amt=9800, r="R3", split="validation"))
    tx, fe = write_dataset(tmp_path, rows)
    assert hits(evaluate_rules(tx, fe, R1, "validation")) == {"t3": ["R1"]}


def test_disabled_rule_never_fires(tmp_path):
    rows = [row(i, 60 * i, amt=9500 + i, r=f"R{i}", c1=50, c24=50) for i in range(4)]
    tx, fe = write_dataset(tmp_path, rows)
    rules = [RuleSpec(r.id, r.description, {**r.params, "thresholds": {"US Dollar": 10000.0}}
                      if r.id == "R1" else r.params, enabled=False) for r in DEFAULT_RULES]
    assert all(v == [] for v in hits(evaluate_rules(tx, fe, rules, "validation")).values())
    assert evaluate_rules(tx, fe, rules, "validation").num_rows == 4


def test_unknown_rule_id_is_rejected(tmp_path):
    tx, fe = write_dataset(tmp_path, [row(0, 0)])
    with pytest.raises(ValueError):
        evaluate_rules(tx, fe, [RuleSpec("R9", "nope")], "validation")


def test_rules_never_read_labels(tmp_path):
    rows = [row(i, 30 * i, s="A", r="B" if i % 2 else "C", amt=9500 + i, c1=12, c24=14,
                label=i % 2) for i in range(8)]
    rows += [row(8, 400, s="B", r="A", amt=9503), row(9, 410, s="A", r="B", amt=9500)]
    rules = [RuleSpec(r.id, r.description, {**r.params, "thresholds": {"US Dollar": 10000.0}}
                      if r.id == "R1" else r.params) for r in DEFAULT_RULES]
    outputs = []
    variants = (("base", {}), ("flip", {"label_flip": True}), ("drop", {"drop_label": True}))
    for name, kwargs in variants:
        d = tmp_path / name
        d.mkdir()
        tx, fe = write_dataset(d, rows, **kwargs)
        outputs.append(evaluate_rules(tx, fe, rules, "validation").to_pylist())
    assert outputs[0] == outputs[1] == outputs[2]
    assert any(o["rule_ids"] for o in outputs[0])  # the scenario does fire something


def test_default_rules_are_r1_to_r3_and_enabled():
    assert [r.id for r in DEFAULT_RULES] == ["R1", "R2", "R3"]
    assert all(r.enabled for r in DEFAULT_RULES)


def test_fit_rule_params_meets_cap_and_matches_evaluate_on_fixture(tmp_path):
    tx = FIXTURE_DATA_DIR / "processed" / "transactions.parquet"
    fe = FIXTURE_DATA_DIR / "processed" / "features.parquet"
    cap = 0.05
    fitted = fit_rule_params(tx, fe, "train", cap=cap)
    assert set(fitted) >= {"R1", "R2", "R3", "train_rows", "fire_counts", "fire_rates"}
    assert fitted["train_rows"] == 400
    for rid, rate in fitted["fire_rates"].items():
        assert rate <= cap, rid
    assert fitted["R1"]["thresholds"]["default"] == 10000.0
    # the fitted rules, evaluated on train, fire exactly as often as the fit recorded
    table = evaluate_rules(tx, fe, apply_fitted_params(fitted), "train")
    for rid, expected in fitted["fire_counts"].items():
        assert sum(rid in ids for ids in table.column("rule_ids").to_pylist()) == expected, rid
    # deterministic
    assert fit_rule_params(tx, fe, "train", cap=cap) == fitted


def test_split_none_returns_every_split(tmp_path):
    rows = [row(i, 60 * i, amt=9500 + i, r=f"R{i}", split="train" if i < 2 else "validation")
            for i in range(4)]
    tx, fe = write_dataset(tmp_path, rows)
    table = evaluate_rules(tx, fe, R1, None)
    assert table.num_rows == 4
    assert hits(table)["t3"] == ["R1"]

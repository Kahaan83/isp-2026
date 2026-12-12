"""Task 1.3: leakage-safe daily graph snapshots and their attachment to the feature table."""

from __future__ import annotations

from datetime import date

import duckdb
import networkx as nx
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fraudlens.detection.graph_features import (
    GRAPH_COLUMNS,
    attach_graph_features,
    build_daily_snapshots,
    scc_sizes,
    short_cycle_flags,
)
from fraudlens.identity import canonical_account_key
from tests.conftest import FIXTURE_DATA_DIR
from tests.test_rules import row, write_dataset

FIX_TX = FIXTURE_DATA_DIR / "processed" / "transactions.parquet"
FIX_FE = FIXTURE_DATA_DIR / "processed" / "features.parquet"


def key(account: str, bank: str = "010") -> str:
    return canonical_account_key(bank, account)


def snapshot_rows(path, day: date):
    t = pq.read_table(path)
    out = {}
    for r in t.to_pylist():
        if r["day"] == day:
            out[r["account_key"]] = r
    return out


@pytest.fixture(scope="module")
def fixture_snapshots(tmp_path_factory):
    out = tmp_path_factory.mktemp("snap") / "graph_snapshots.parquet"
    build_daily_snapshots(FIX_TX, out)
    return out


def fixture_key(account: str) -> str:
    con = duckdb.connect()
    bank = con.execute(
        f"SELECT sender_bank_id FROM '{FIX_TX.as_posix()}' WHERE sender_account_id = ? "
        f"UNION SELECT receiver_bank_id FROM '{FIX_TX.as_posix()}' WHERE receiver_account_id = ?",
        [account, account],
    ).fetchall()
    assert len(bank) == 1, account
    return canonical_account_key(bank[0][0], account)


def test_cycle_detected_for_c1_c2_c3(fixture_snapshots):
    snap = snapshot_rows(fixture_snapshots, date(2022, 9, 10))  # cycle edges are on 09-09
    for account in ("C1", "C2", "C3"):
        r = snap[fixture_key(account)]
        assert r["in_short_cycle"] is True, account
        assert r["scc_size"] == 3, account
    assert snap[fixture_key("FANIN")]["in_short_cycle"] is False


def test_cycle_absent_before_its_edges_exist(fixture_snapshots):
    assert fixture_key("C1") not in snapshot_rows(fixture_snapshots, date(2022, 9, 9))


def test_fanin_degree(fixture_snapshots):
    fanin = fixture_key("FANIN")
    # 12 distinct senders, the 6th (09-09 23:05) is the last one before midnight of 09-10
    assert snapshot_rows(fixture_snapshots, date(2022, 9, 10))[fanin]["in_degree"] == 6
    last = snapshot_rows(fixture_snapshots, date(2022, 9, 11))[fanin]
    assert last["in_degree"] == 12 and last["out_degree"] == 0 and last["fan_ratio"] == 1.0
    con = duckdb.connect()
    expected = con.execute(
        f"SELECT count(DISTINCT sender_account_id) FROM '{FIX_TX.as_posix()}' "
        f"WHERE receiver_account_id = 'FANIN' AND timestamp >= '2022-09-04' "
        f"AND timestamp < '2022-09-11'"
    ).fetchall()[0][0]
    assert expected == 12


def test_snapshot_excludes_same_day_edges(tmp_path):
    rows = [
        row(0, 0, s="X", r="Y"),  # 2022-09-05 08:00
        row(1, 24 * 60 * 2, s="P", r="Q"),  # 09-07: only gives the range two more days
    ]
    tx, _ = write_dataset(tmp_path, rows)
    out = tmp_path / "snap.parquet"
    build_daily_snapshots(tx, out)
    assert key("X") not in snapshot_rows(out, date(2022, 9, 5))  # same day: absent
    after = snapshot_rows(out, date(2022, 9, 6))
    assert after[key("X")]["out_degree"] == 1 and after[key("Y")]["in_degree"] == 1


def test_snapshot_window_is_seven_days(tmp_path):
    rows = [row(0, 0, s="X", r="Y"), row(1, 24 * 60 * 9, s="P", r="Q")]  # 09-05 and 09-14
    tx, _ = write_dataset(tmp_path, rows)
    out = tmp_path / "snap.parquet"
    build_daily_snapshots(tx, out)
    assert key("X") in snapshot_rows(out, date(2022, 9, 12))  # window [09-05, 09-12)
    assert key("X") not in snapshot_rows(out, date(2022, 9, 13))  # window [09-06, 09-13)


def test_self_transfers_are_not_edges(tmp_path):
    rows = [row(0, 0, s="X", r="X"), row(1, 24 * 60, s="P", r="Q")]
    tx, _ = write_dataset(tmp_path, rows)
    out = tmp_path / "snap.parquet"
    build_daily_snapshots(tx, out)
    assert key("X") not in snapshot_rows(out, date(2022, 9, 6))


def test_cp_rule_share_counts_counterparties_with_earlier_hits(tmp_path):
    rows = [
        row(0, 0, s="B", r="A"),  # B sends to A on 09-05 and this send has a rule hit
        row(1, 10, s="A", r="C"),  # C has no hit
        row(2, 24 * 60 + 5, s="D", r="E"),  # a transaction on 09-06
        row(3, 24 * 60 + 10, s="B", r="F"),  # B's hit on 09-06 is not "earlier" for day 09-06
    ]
    tx, _ = write_dataset(tmp_path, rows)
    hits = tmp_path / "hits.parquet"
    pq.write_table(
        pa.table({"transaction_id": ["t0", "t3"], "rule_ids": [["R1"], ["R2"]]}), hits
    )
    out = tmp_path / "snap.parquet"
    build_daily_snapshots(tx, out, rule_hits=hits)
    day6 = snapshot_rows(out, date(2022, 9, 6))
    assert day6[key("A")]["cp_rule_share"] == 0.5  # counterparties B (hit on 09-05) and C
    assert day6[key("C")]["cp_rule_share"] == 0.0  # its only counterparty is A: no hit by A
    # without rule hits the column is zero
    build_daily_snapshots(tx, tmp_path / "snap0.parquet")
    assert snapshot_rows(tmp_path / "snap0.parquet", date(2022, 9, 6))[key("A")][
        "cp_rule_share"
    ] == 0.0


def test_no_label_or_split_columns_in_output(tmp_path, fixture_snapshots):
    cols = pq.read_table(fixture_snapshots).column_names
    assert cols == ["day", "account_key", *GRAPH_COLUMNS]
    # and the builder runs on transactions that have no label column at all
    tx, _ = write_dataset(tmp_path, [row(0, 0), row(1, 24 * 60, s="P", r="Q")], drop_label=True)
    build_daily_snapshots(tx, tmp_path / "s.parquet")


def test_attach_preserves_row_count_and_ids(tmp_path, fixture_snapshots):
    out = tmp_path / "features_graph.parquet"
    attach_graph_features(FIX_FE, FIX_TX, fixture_snapshots, out)
    base, joined = pq.read_table(FIX_FE), pq.read_table(out)
    assert joined.num_rows == base.num_rows
    assert sorted(joined.column("transaction_id").to_pylist()) == sorted(
        base.column("transaction_id").to_pylist()
    )
    new = [c for c in joined.column_names if c not in base.column_names]
    assert new == [f"{p}_{c}" for p in ("sender", "receiver") for c in GRAPH_COLUMNS]
    assert set(base.column_names) <= set(joined.column_names)
    assert "day" not in joined.column_names


def test_attach_joins_on_the_transaction_day_and_defaults_to_zero(tmp_path):
    rows = [
        row(0, 0, s="X", r="Y", split="train"),  # 09-05 08:00, first day: no snapshot at all
        row(1, 24 * 60, s="X", r="Z", split="train"),  # 09-06: X has one earlier send
        row(2, 24 * 60 * 3, s="N", r="M", split="train"),  # 09-08: X is outside the receiver side
    ]
    tx, fe = write_dataset(tmp_path, rows)
    snaps, out = tmp_path / "snap.parquet", tmp_path / "fg.parquet"
    build_daily_snapshots(tx, snaps)
    attach_graph_features(fe, tx, snaps, out)
    got = {r["transaction_id"]: r for r in pq.read_table(out).to_pylist()}
    assert got["t0"]["sender_out_degree"] == 0 and got["t0"]["sender_in_short_cycle"] is False
    assert got["t1"]["sender_out_degree"] == 1  # edge X->Y from day 09-05 only
    assert got["t1"]["receiver_in_degree"] == 0  # Z is new
    assert got["t2"]["sender_out_degree"] == 0 and got["t2"]["receiver_in_degree"] == 0


def test_attach_never_sees_the_transactions_own_edge(tmp_path):
    rows = [row(0, 0, s="X", r="Y"), row(1, 60, s="X", r="Y"), row(2, 24 * 60 * 2, s="P", r="Q")]
    tx, fe = write_dataset(tmp_path, rows)
    snaps, out = tmp_path / "snap.parquet", tmp_path / "fg.parquet"
    build_daily_snapshots(tx, snaps)
    attach_graph_features(fe, tx, snaps, out)
    got = {r["transaction_id"]: r for r in pq.read_table(out).to_pylist()}
    assert got["t0"]["sender_out_degree"] == 0 and got["t1"]["sender_out_degree"] == 0


@pytest.mark.parametrize("seed", range(6))
def test_short_cycles_and_scc_match_networkx(seed):
    rng = np.random.default_rng(seed)
    n = int(rng.integers(8, 40))
    pairs = {
        (int(a), int(b))
        for a, b in zip(rng.integers(0, n, 3 * n), rng.integers(0, n, 3 * n), strict=True)
        if a != b
    }
    src = np.array([p[0] for p in pairs])
    dst = np.array([p[1] for p in pairs])
    graph = nx.DiGraph(sorted(pairs))
    graph.add_nodes_from(range(n))
    on_cycle = set()
    for cycle in nx.simple_cycles(graph, length_bound=4):
        on_cycle.update(cycle)
    flags = short_cycle_flags(src, dst, n)
    assert {i for i in range(n) if flags[i]} == on_cycle
    sizes = scc_sizes(src, dst, n)
    for comp in nx.strongly_connected_components(graph):
        for node in comp:
            assert sizes[node] == len(comp)


def test_five_cycle_is_not_a_short_cycle():
    src, dst = np.array([0, 1, 2, 3, 4]), np.array([1, 2, 3, 4, 0])
    assert not short_cycle_flags(src, dst, 5).any()
    assert (scc_sizes(src, dst, 5) == 5).all()


def test_two_cycle_and_four_cycle_are_short():
    assert short_cycle_flags(np.array([0, 1]), np.array([1, 0]), 2).all()
    src, dst = np.array([0, 1, 2, 3]), np.array([1, 2, 3, 0])
    assert short_cycle_flags(src, dst, 4).all()


def test_block_boundaries_do_not_change_the_answer(monkeypatch):
    import fraudlens.detection.graph_features as gf

    rng = np.random.default_rng(3)
    n = 60
    pairs = {(int(a), int(b)) for a, b in rng.integers(0, n, (150, 2)) if a != b}
    src = np.array([p[0] for p in sorted(pairs)])
    dst = np.array([p[1] for p in sorted(pairs)])
    whole = short_cycle_flags(src, dst, n)
    monkeypatch.setattr(gf, "BLOCK_ROWS", 7)
    assert (short_cycle_flags(src, dst, n) == whole).all()


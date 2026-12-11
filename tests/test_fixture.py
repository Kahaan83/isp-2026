import sys
from pathlib import Path

import duckdb

from fraudlens.config import REPO

SMALL = Path(__file__).parent / "fixtures" / "small"
TX = (SMALL / "processed" / "transactions.parquet").as_posix()
ACCOUNTS = (SMALL / "processed" / "accounts.parquet").as_posix()
FEATURES = (SMALL / "processed" / "features.parquet").as_posix()
PATTERNS = SMALL / "raw" / "HI-Small_Patterns.txt"


def q(sql: str, params=None):
    with duckdb.connect() as con:
        return con.execute(sql, params or []).fetchall()


def test_fixture_has_expected_shapes():
    total, first, last = q(f"SELECT count(*), min(timestamp), max(timestamp) FROM '{TX}'")[0]
    assert 550 <= total <= 650
    assert str(first) >= "2022-09-01" and str(last) < "2022-09-13"
    senders = dict(q(f"SELECT sender_account_id, count(*) FROM '{TX}' GROUP BY 1"))
    receivers = dict(q(f"SELECT receiver_account_id, count(*) FROM '{TX}' GROUP BY 1"))
    for name in ("HEAVY", "C1", "C2", "C3", "FANIN", "MULE", "PAD1", "PAD2"):
        assert name in senders or name in receivers, name
    assert senders["HEAVY"] == 300
    heavy_ccy = q(f"SELECT DISTINCT payment_currency FROM '{TX}' WHERE sender_account_id='HEAVY'")
    assert len(heavy_ccy) == 3
    fanin = q(
        f"SELECT count(DISTINCT sender_account_id) FROM '{TX}' WHERE receiver_account_id='FANIN'"
    )[0][0]
    assert fanin == 12


def test_fixture_cycle_and_mule_shapes():
    cycle = q(
        f"SELECT sender_account_id, receiver_account_id FROM '{TX}' "
        "WHERE sender_account_id IN ('C1','C2','C3') AND receiver_account_id IN ('C1','C2','C3')"
    )
    assert set(cycle) == {("C1", "C2"), ("C2", "C3"), ("C3", "C1")}
    in_last, out_first = q(
        f"SELECT (SELECT max(timestamp) FROM '{TX}' WHERE receiver_account_id='MULE'),"
        f"       (SELECT min(timestamp) FROM '{TX}' WHERE sender_account_id='MULE')"
    )[0]
    assert in_last < out_first
    assert (out_first - in_last).total_seconds() < 6 * 3600


def test_fixture_zero_padded_bank_variants():
    banks = q(
        f"SELECT account, list(DISTINCT bank ORDER BY bank) FROM ("
        f" SELECT sender_account_id account, sender_bank_id bank FROM '{TX}' UNION ALL"
        f" SELECT receiver_account_id, receiver_bank_id FROM '{TX}')"
        " WHERE account IN ('PAD1','PAD2') GROUP BY 1 ORDER BY 1"
    )
    assert banks == [("PAD1", ["020", "20"]), ("PAD2", ["0011", "11"])]
    # The accounts file holds the unpadded form, as in the real data.
    assert q(f"SELECT bank_id FROM '{ACCOUNTS}' WHERE account_number='PAD1'") == [("20",)]


def test_fixture_covers_every_split():
    splits = dict(q(f"SELECT split, count(*) FROM '{FEATURES}' GROUP BY 1"))
    assert set(splits) == {"train", "validation", "primary_test", "tail_stress"}


def test_patterns_file_attempts_match_fixture_rows():
    text = PATTERNS.read_text(encoding="utf-8")
    assert text.count("BEGIN LAUNDERING ATTEMPT - FAN-IN") == 1
    assert text.count("BEGIN LAUNDERING ATTEMPT - CYCLE") == 1
    rows = [
        line.split(",")
        for line in text.splitlines()
        if line and not line.startswith(("BEGIN", "END"))
    ]
    assert len(rows) == 12 + 3
    for ts, from_bank, from_acct, to_bank, to_acct, *_ in rows:
        hits = q(
            f"SELECT count(*) FROM '{TX}' WHERE strftime(timestamp, '%Y/%m/%d %H:%M') = ?"
            " AND sender_bank_id = ? AND sender_account_id = ?"
            " AND receiver_bank_id = ? AND receiver_account_id = ?",
            [ts, from_bank, from_acct, to_bank, to_acct],
        )[0][0]
        assert hits == 1, (ts, from_acct, to_acct)


def test_fixture_features_match_pipeline(tmp_path):
    sys.path.insert(0, str(REPO / "ml" / "training"))
    import build_features as bf

    out = tmp_path / "features.parquet"
    bf.build_features(Path(TX), out, tmp_path / "work", buckets=2)
    fresh = out.as_posix()
    assert q(f"SELECT count(*) FROM '{fresh}'") == q(f"SELECT count(*) FROM '{FEATURES}'")
    assert q(f"DESCRIBE SELECT * FROM '{fresh}'") == q(f"DESCRIBE SELECT * FROM '{FEATURES}'")
    differing = q(
        f"SELECT count(*) FROM (SELECT * FROM '{fresh}' EXCEPT SELECT * FROM '{FEATURES}')"
    )[0][0]
    assert differing == 0


def test_fixture_settings_point_at_fixture(fixture_settings):
    assert (fixture_settings.data_dir / "processed" / "transactions.parquet").is_file()
    assert (fixture_settings.data_dir / "raw" / "HI-Small_Patterns.txt").is_file()

"""Task 1.1: the patterns-file parser and matcher."""

from __future__ import annotations

from decimal import Decimal

import duckdb
import pyarrow.parquet as pq
import pytest

from fraudlens.detection.patterns import match_patterns, parse_patterns
from tests.conftest import FIXTURE_DATA_DIR

PATTERNS = FIXTURE_DATA_DIR / "raw" / "HI-Small_Patterns.txt"
TRANSACTIONS = FIXTURE_DATA_DIR / "processed" / "transactions.parquet"


def test_parse_two_attempts_with_typologies():
    rows = list(parse_patterns(PATTERNS))
    assert len(rows) == 15
    assert {(r.attempt_id, r.typology) for r in rows} == {(1, "FAN-IN"), (2, "CYCLE")}
    assert sum(r.attempt_id == 1 for r in rows) == 12
    first = rows[0]
    assert first.sender_bank == "200" and first.receiver_account == "FANIN"
    assert first.amount_paid == Decimal("986.29")


def test_match_rate_full_on_fixture(tmp_path):
    report = match_patterns(PATTERNS, TRANSACTIONS, tmp_path / "pattern_membership.parquet")
    assert (report.rows, report.matched, report.ambiguous, report.unmatched) == (15, 15, 0, 0)
    table = pq.read_table(tmp_path / "pattern_membership.parquet")
    assert table.column_names == ["transaction_id", "attempt_id", "typology"]
    assert table.num_rows == 15
    assert len(set(table.column("transaction_id").to_pylist())) == 15


def test_matched_rows_are_the_laundering_rows(tmp_path):
    """Sanity check against the fixture's own labels (the test may read them; the code may not)."""
    match_patterns(PATTERNS, TRANSACTIONS, tmp_path / "m.parquet")
    con = duckdb.connect()
    member = (tmp_path / "m.parquet").as_posix()
    ids = {r[0] for r in con.execute(f"SELECT transaction_id FROM '{member}'").fetchall()}
    positives = {
        r[0]
        for r in con.execute(
            f"SELECT transaction_id FROM '{TRANSACTIONS.as_posix()}' WHERE is_laundering = 1"
        ).fetchall()
    }
    assert ids <= positives


def test_ambiguous_rows_not_written(tmp_path):
    """A transaction duplicated under a new id makes its pattern row ambiguous."""
    con = duckdb.connect()
    dup = tmp_path / "tx_dup.parquet"
    con.execute(
        f"""
        COPY (
            SELECT * FROM '{TRANSACTIONS.as_posix()}'
            UNION ALL
            SELECT * FROM (
                SELECT 'dup-of-' || transaction_id AS transaction_id, * EXCLUDE (transaction_id)
                FROM '{TRANSACTIONS.as_posix()}'
                WHERE receiver_account_id = 'FANIN'
                ORDER BY timestamp LIMIT 1
            )
        ) TO '{dup.as_posix()}' (FORMAT parquet)
        """
    )
    report = match_patterns(PATTERNS, dup, tmp_path / "m.parquet")
    assert report.rows == 15
    assert report.ambiguous == 1
    assert report.matched == 14 and report.unmatched == 0
    assert pq.read_table(tmp_path / "m.parquet").num_rows == 14


def test_unmatched_row_counted(tmp_path):
    patterns = tmp_path / "p.txt"
    patterns.write_text(
        "BEGIN LAUNDERING ATTEMPT - STACK\n"
        "2022/09/09 08:00,200,FS01,30,NOPE,1.00,US Dollar,1.00,US Dollar,ACH,1\n"
        "END LAUNDERING ATTEMPT - STACK\n"
    )
    report = match_patterns(patterns, TRANSACTIONS, tmp_path / "m.parquet")
    assert (report.rows, report.matched, report.ambiguous, report.unmatched) == (1, 0, 0, 1)


def test_padded_bank_ids_match(tmp_path):
    """The real file zero-pads bank ids ("00200"); transactions store them unpadded or padded
    differently. Both normalise to the same canonical key."""
    patterns = tmp_path / "p.txt"
    patterns.write_text(
        "BEGIN LAUNDERING ATTEMPT - FAN-IN:  Max 16-degree Fan-In\n"
        "2022/09/09 08:00,00200,FS01,0030,FANIN,986.29,US Dollar,986.29,US Dollar,ACH,1\n"
        "END LAUNDERING ATTEMPT - FAN-IN\n"
    )
    report = match_patterns(patterns, TRANSACTIONS, tmp_path / "m.parquet")
    assert report.matched == 1


def test_real_format_headers_and_suffixes(tmp_path):
    """Headers in the real file carry suffixes; the typology is the name before them."""
    patterns = tmp_path / "p.txt"
    patterns.write_text(
        "BEGIN LAUNDERING ATTEMPT - GATHER-SCATTER:  Max 16-degree Fan-In\n"
        "2022/09/01 00:06,021174,800737690,012,80011F990,2848.96,Euro,2848.96,Euro,ACH,1\n"
        "END LAUNDERING ATTEMPT - GATHER-SCATTER\n"
        "\n"
        "BEGIN LAUNDERING ATTEMPT - BIPARTITE\n"
        "2022/09/01 00:07,021174,800737690,012,80011F990,1.00,Euro,1.00,Euro,ACH,1\n"
        "END LAUNDERING ATTEMPT - BIPARTITE\n"
        "BEGIN LAUNDERING ATTEMPT - RANDOM:  Max 5 hops\n"
        "2022/09/01 00:08,021174,800737690,012,80011F990,1.00,Euro,1.00,Euro,ACH,1\n"
        "END LAUNDERING ATTEMPT - RANDOM\n"
    )
    rows = list(parse_patterns(patterns))
    assert [(r.attempt_id, r.typology) for r in rows] == [
        (1, "GATHER-SCATTER"),
        (2, "BIPARTITE"),
        (3, "RANDOM"),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "BEGIN LAUNDERING ATTEMPT - NOPE\n",
        "2022/09/09 08:00,1,A,2,B,1.00,Euro,1.00,Euro,ACH,1\n",
        "BEGIN LAUNDERING ATTEMPT - STACK\n2022/09/09 08:00,1,A,2,B,1.00\n"
        "END LAUNDERING ATTEMPT - STACK\n",
        "BEGIN LAUNDERING ATTEMPT - STACK\n",
    ],
)
def test_malformed_files_are_rejected(tmp_path, text):
    path = tmp_path / "bad.txt"
    path.write_text(text)
    with pytest.raises(ValueError):
        list(parse_patterns(path))


def test_matcher_never_reads_the_label_column(tmp_path):
    """Dropping is_laundering from the transactions must not change anything."""
    con = duckdb.connect()
    nolabel = tmp_path / "tx_nolabel.parquet"
    con.execute(
        f"COPY (SELECT * EXCLUDE (is_laundering) FROM '{TRANSACTIONS.as_posix()}') "
        f"TO '{nolabel.as_posix()}' (FORMAT parquet)"
    )
    report = match_patterns(PATTERNS, nolabel, tmp_path / "m.parquet")
    assert report.matched == 15

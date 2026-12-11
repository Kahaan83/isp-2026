import hashlib
import json
from pathlib import Path

import duckdb

from scripts.check_data import RAW_FILES, check_processed, check_raw, expected_transaction_id

FIXTURES = Path(__file__).parent / "fixtures"
MANIFEST = FIXTURES / "manifest_small.json"

ROWS = [
    ("t1", "2022-09-01 00:00:00", "train", 0),
    ("t2", "2022-09-03 10:00:00", "train", 1),
    ("t3", "2022-09-07 23:59:00", "train", 0),
    ("v1", "2022-09-08 00:00:00", "validation", 1),
    ("v2", "2022-09-08 12:00:00", "validation", 0),
]


def write_features(data_dir: Path, rows) -> None:
    processed = data_dir / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE f(transaction_id VARCHAR, timestamp TIMESTAMP, split VARCHAR,"
        " is_laundering INTEGER)"
    )
    con.executemany("INSERT INTO f VALUES (?, ?, ?, ?)", rows)
    out = (processed / "features.parquet").as_posix()
    con.execute(f"COPY f TO '{out}' (FORMAT parquet)")
    con.close()


def test_check_raw_lists_missing_files(tmp_path):
    assert sorted(check_raw(tmp_path)) == sorted(RAW_FILES)


def test_check_raw_empty_when_all_present(tmp_path):
    (tmp_path / "raw").mkdir()
    for name in RAW_FILES:
        (tmp_path / "raw" / name).write_text("x")
    assert check_raw(tmp_path) == []


def test_check_processed_ok_on_matching_data(tmp_path):
    write_features(tmp_path, ROWS)
    report = check_processed(tmp_path, MANIFEST)
    assert report.ok, report.mismatches
    assert report.mismatches == []


def test_check_processed_detects_count_mismatch(tmp_path):
    write_features(tmp_path, ROWS[:-1])  # one validation row short
    report = check_processed(tmp_path, MANIFEST)
    assert report.ok is False
    assert any("validation" in m and "transactions" in m for m in report.mismatches)


def test_check_processed_detects_timestamp_mismatch(tmp_path):
    rows = [*ROWS[:2], ("t3", "2022-09-07 23:00:00", "train", 0), *ROWS[3:]]
    write_features(tmp_path, rows)
    report = check_processed(tmp_path, MANIFEST)
    assert report.ok is False
    assert any("train" in m and "last_timestamp" in m for m in report.mismatches)


def test_check_processed_compares_raw_sha256_when_manifest_has_it(tmp_path):
    write_features(tmp_path, ROWS)
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "HI-Small_Trans.csv").write_text("header\n")
    manifest = json.loads(MANIFEST.read_text())
    manifest["raw_sha256"] = {"HI-Small_Trans.csv": "0" * 64}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    report = check_processed(tmp_path, path)
    assert report.ok is False
    assert any("HI-Small_Trans.csv" in m and "sha256" in m for m in report.mismatches)


def test_expected_transaction_id_matches_prepare_data_rule():
    digest = "ab" * 32
    want = hashlib.sha256(f"sha256:{digest}:7".encode()).hexdigest()
    assert expected_transaction_id(digest, 7) == want


def test_check_processed_missing_parquet_is_a_mismatch(tmp_path):
    report = check_processed(tmp_path, MANIFEST)
    assert report.ok is False
    assert any("features.parquet" in m for m in report.mismatches)

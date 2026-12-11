"""Check the raw HI-Small files and the processed outputs against the Phase 008 manifest.

Usage: python scripts/check_data.py [--manifest PATH] [--data-dir PATH]

Compared: per-split transactions, positives, first and last timestamps, total rows, and raw
SHA-256 values when the manifest records them (key "raw_sha256"). Output Parquet hashes are
only reported: writer versions and compression make them differ between machines.

build_features.py --full rewrites docs/data/split_manifest.json, so after a rebuild compare
against the committed copy (git show master:docs/data/split_manifest.json > ref.json).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

REPO = Path(__file__).resolve().parents[1]
RAW_FILES = ("HI-Small_Trans.csv", "HI-Small_accounts.csv", "HI-Small_Patterns.txt")
DEFAULT_MANIFEST = REPO / "docs" / "data" / "split_manifest.json"
ID_SAMPLE_ROWS = (1, 2, 1000, 1_000_000, 5_078_345)


@dataclass
class CheckReport:
    ok: bool
    mismatches: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)


def check_raw(data_dir: Path) -> list[str]:
    """Names of the raw HI-Small files missing from data_dir/raw."""
    return [name for name in RAW_FILES if not (data_dir / "raw" / name).is_file()]


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def expected_transaction_id(source_sha256: str, row_position: int) -> str:
    """The transaction_id prepare_data.py derives for a one-based source data-row position."""
    return hashlib.sha256(f"sha256:{source_sha256}:{row_position}".encode()).hexdigest()


def _sql_path(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def _ts(value) -> str:
    return str(value)[:19]


def check_processed(data_dir: Path, manifest: Path) -> CheckReport:
    expected = json.loads(Path(manifest).read_text(encoding="utf-8"))
    report = CheckReport(ok=True)
    features = data_dir / "processed" / "features.parquet"
    if not features.is_file():
        report.mismatches.append(f"missing {features.as_posix()} (run build_features.py --full)")
        report.ok = False
        return report

    con = duckdb.connect()
    try:
        rows = con.execute(
            "SELECT split, count(*), coalesce(sum(is_laundering), 0), min(timestamp),"
            f" max(timestamp) FROM read_parquet({_sql_path(features)}) GROUP BY split"
        ).fetchall()
        actual = {
            r[0]: {
                "transactions": r[1],
                "positives": r[2],
                "first_timestamp": _ts(r[3]),
                "last_timestamp": _ts(r[4]),
            }
            for r in rows
        }

        for split in expected["splits"]:
            name = split["name"]
            got = actual.pop(name, None)
            if got is None:
                report.mismatches.append(f"{name}: split missing from features.parquet")
                continue
            for key in ("transactions", "positives", "first_timestamp", "last_timestamp"):
                if key in split and str(got[key]) != str(split[key]):
                    report.mismatches.append(f"{name}: {key} expected {split[key]}, got {got[key]}")
        for name in actual:
            report.mismatches.append(f"{name}: unexpected split in features.parquet")

        total = con.execute(f"SELECT count(*) FROM read_parquet({_sql_path(features)})").fetchone()[
            0
        ]
        if "total_transactions" in expected and total != expected["total_transactions"]:
            report.mismatches.append(
                f"total_transactions expected {expected['total_transactions']}, got {total}"
            )

        trans_csv = data_dir / "raw" / "HI-Small_Trans.csv"
        for name, want in expected.get("raw_sha256", {}).items():
            path = data_dir / "raw" / name
            if not path.is_file():
                report.mismatches.append(f"{name}: raw file missing, cannot check sha256")
                continue
            got = file_sha256(path)
            if got != want:
                report.mismatches.append(f"{name}: sha256 expected {want}, got {got}")
        if "raw_sha256" not in expected:
            report.info.append("manifest records no raw_sha256; raw hashes reported below only")

        for name in RAW_FILES:
            path = data_dir / "raw" / name
            if path.is_file():
                report.info.append(f"raw sha256 {name} = {file_sha256(path)}")

        # Tie the raw transaction file to the processed ids: transaction_id is derived from the
        # raw file's SHA-256 and the source row position, so a different download shows up here.
        transactions = data_dir / "processed" / "transactions.parquet"
        if trans_csv.is_file() and transactions.is_file():
            digest = file_sha256(trans_csv)
            ids = [expected_transaction_id(digest, n) for n in ID_SAMPLE_ROWS if n <= total]
            found = con.execute(
                f"SELECT count(*) FROM read_parquet({_sql_path(transactions)})"
                " WHERE transaction_id IN (SELECT unnest(?))",
                [ids],
            ).fetchone()[0]
            if found != len(ids):
                report.mismatches.append(
                    f"transaction_id: {found} of {len(ids)} sampled ids derived from the raw"
                    " HI-Small_Trans.csv hash exist in transactions.parquet"
                )
            else:
                report.info.append(f"transaction_id: {found}/{len(ids)} sampled ids match raw hash")

        for parquet in sorted((data_dir / "processed").glob("*.parquet")):
            report.info.append(f"(info only) {parquet.name} sha256 = {file_sha256(parquet)}")
    finally:
        con.close()

    report.ok = not report.mismatches
    return report


def main(argv: list[str] | None = None) -> int:
    sys.path.insert(0, str(REPO))
    from fraudlens.config import get_settings

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    data_dir = args.data_dir or get_settings().data_dir

    missing = check_raw(data_dir)
    for name in missing:
        print(f"MISSING raw file: {(data_dir / 'raw' / name).as_posix()}")
    report = check_processed(data_dir, args.manifest)
    for line in report.info:
        print(line)
    for line in report.mismatches:
        print(f"MISMATCH {line}")
    if report.ok and not missing:
        print("OK")
        return 0
    print("FAILED")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

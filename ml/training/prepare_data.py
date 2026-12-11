"""Validate, standardize, and export the HI-Small raw datasets."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import tempfile
import sys
import time
from pathlib import Path
from typing import Any

import duckdb


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from fraudlens.config import get_settings  # noqa: E402

DATA = get_settings().data_dir
WORK = get_settings().work_dir
RAW = DATA / "raw"
OUTPUT = DATA / "processed"
TRANSACTIONS_INPUT = RAW / "HI-Small_Trans.csv"
ACCOUNTS_INPUT = RAW / "HI-Small_accounts.csv"
TRANSACTION_OUTPUT = OUTPUT / "transactions.parquet"
ACCOUNTS_OUTPUT = OUTPUT / "accounts.parquet"

TRANSACTION_HEADER = [
    "Timestamp",
    "From Bank",
    "Account",
    "To Bank",
    "Account",
    "Amount Received",
    "Receiving Currency",
    "Amount Paid",
    "Payment Currency",
    "Payment Format",
    "Is Laundering",
]
ACCOUNT_HEADER = [
    "Bank Name",
    "Bank ID",
    "Account Number",
    "Entity ID",
    "Entity Name",
]
TRANSACTION_SOURCE_COLUMNS = [f"source_{index}" for index in range(11)]


def sql_string(value: str | Path) -> str:
    """Return a safely quoted SQL string literal."""
    return "'" + str(value).replace("'", "''") + "'"


def sql_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def read_transaction_source(path: Path) -> str:
    """Read every CSV field as text and retain physical source row positions."""
    columns = ", ".join(
        f"{sql_string(name)}: 'VARCHAR'" for name in TRANSACTION_SOURCE_COLUMNS
    )
    names = ", ".join(
        [sql_identifier(name) for name in TRANSACTION_SOURCE_COLUMNS]
        + ["source_row_position"]
    )
    return (
        f"read_csv({sql_string(path)}, header=false, skip=1, "
        f"columns={{{columns}}}, all_varchar=true, parallel=false) "
        f"WITH ORDINALITY AS source_rows({names})"
    )


def read_account_source(path: Path) -> str:
    return f"read_csv({sql_string(path)}, all_varchar=true, parallel=false)"


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_header(path: Path, expected: list[str]) -> None:
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        actual = next(csv.reader(source))
    if actual != expected:
        raise ValueError(f"Unexpected CSV header in {path.name}: {actual!r}")


def scalar_dict(connection: duckdb.DuckDBPyConnection, query: str) -> dict[str, Any]:
    result = connection.execute(query)
    return dict(zip((column[0] for column in result.description), result.fetchone()))


def infer_decimal_type(
    connection: duckdb.DuckDBPyConnection, transaction_source: str
) -> tuple[int, int, dict[str, Any]]:
    shape_query = f"""
        SELECT
          max(length(regexp_extract(source_5, '^[+-]?([0-9]+)', 1))) AS received_integer_digits,
          max(length(regexp_extract(source_7, '^[+-]?([0-9]+)', 1))) AS paid_integer_digits,
          max(length(regexp_extract(source_5, '[.]([0-9]+)$', 1))) AS received_scale,
          max(length(regexp_extract(source_7, '[.]([0-9]+)$', 1))) AS paid_scale,
          count(*) FILTER (
            WHERE NOT regexp_full_match(trim(source_5), '^[+-]?[0-9]+([.][0-9]+)?$')
          ) AS invalid_received_format,
          count(*) FILTER (
            WHERE NOT regexp_full_match(trim(source_7), '^[+-]?[0-9]+([.][0-9]+)?$')
          ) AS invalid_paid_format
        FROM {transaction_source}
    """
    shape = scalar_dict(connection, shape_query)
    integer_digits = max(
        shape["received_integer_digits"] or 1,
        shape["paid_integer_digits"] or 1,
    )
    scale = max(shape["received_scale"] or 0, shape["paid_scale"] or 0)
    precision = integer_digits + scale
    if precision > 38:
        raise ValueError(
            f"Source amounts require DECIMAL({precision},{scale}); "
            "DuckDB supports at most 38 digits."
        )
    if shape["invalid_received_format"] or shape["invalid_paid_format"]:
        raise ValueError(f"Invalid source amount text found: {shape!r}")
    return precision, scale, shape


def validate_source(
    connection: duckdb.DuckDBPyConnection,
    transaction_source: str,
    decimal_type: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    connection.execute(
        f"""
        CREATE TEMP TABLE source_accounts AS
        SELECT * FROM {read_account_source(ACCOUNTS_INPUT)}
        """
    )
    account_stats = scalar_dict(
        connection,
        """
        SELECT
          count(*) AS account_count,
          count(DISTINCT ("Bank ID", "Account Number")) AS distinct_account_keys,
          count(*) - count(DISTINCT ("Bank ID", "Account Number")) AS duplicate_key_rows,
          count(DISTINCT (
            try_cast("Bank ID" AS BIGINT), "Account Number"
          )) AS distinct_numeric_account_keys,
          count(*) FILTER (WHERE try_cast("Bank ID" AS BIGINT) IS NULL)
            AS invalid_bank_ids,
          count(*) FILTER (
            WHERE "Bank ID" IS NULL OR trim("Bank ID") = ''
               OR "Account Number" IS NULL OR trim("Account Number") = ''
               OR "Bank Name" IS NULL OR trim("Bank Name") = ''
               OR "Entity ID" IS NULL OR trim("Entity ID") = ''
               OR "Entity Name" IS NULL OR trim("Entity Name") = ''
          ) AS rows_with_missing_values
        FROM source_accounts
        """,
    )
    if (
        account_stats["duplicate_key_rows"] != 0
        or account_stats["distinct_numeric_account_keys"]
        != account_stats["account_count"]
        or account_stats["invalid_bank_ids"] != 0
        or account_stats["rows_with_missing_values"] != 0
        or account_stats["account_count"] != 518_581
    ):
        raise ValueError(f"Account key/count/null preflight failed: {account_stats!r}")

    source = transaction_source
    source_summary = scalar_dict(
        connection,
        f"""
        SELECT
          count(*) FILTER (WHERE endpoint.side='sender') AS transaction_count,
          count(*) FILTER (
            WHERE endpoint.side='sender' AND try_cast(source_10 AS INTEGER)=0
          ) AS normal_count,
          count(*) FILTER (
            WHERE endpoint.side='sender' AND try_cast(source_10 AS INTEGER)=1
          ) AS laundering_count,
          count(*) FILTER (
            WHERE endpoint.side='sender'
              AND (source_10 IS NULL OR try_cast(source_10 AS INTEGER) NOT IN (0, 1))
          ) AS invalid_labels,
          count(*) FILTER (
            WHERE endpoint.side='sender'
              AND try_cast(source_0 AS TIMESTAMP) IS NULL
          ) AS invalid_timestamps,
          count(*) FILTER (
            WHERE endpoint.side='sender'
              AND (try_cast(source_5 AS {decimal_type}) IS NULL
                   OR try_cast(source_7 AS {decimal_type}) IS NULL)
          ) AS invalid_amounts,
          count(*) FILTER (
            WHERE endpoint.side='sender'
              AND (source_0 IS NULL OR trim(source_0)=''
                   OR source_1 IS NULL OR trim(source_1)=''
                   OR source_2 IS NULL OR trim(source_2)=''
                   OR source_3 IS NULL OR trim(source_3)=''
                   OR source_4 IS NULL OR trim(source_4)=''
                   OR source_6 IS NULL OR trim(source_6)=''
                   OR source_8 IS NULL OR trim(source_8)=''
                   OR source_9 IS NULL OR trim(source_9)=''
                   OR source_10 IS NULL OR trim(source_10)='')
          ) AS rows_with_missing_values,
          count(*) FILTER (
            WHERE endpoint.side='sender'
              AND (try_cast(source_5 AS {decimal_type}) <= 0
                   OR try_cast(source_7 AS {decimal_type}) <= 0)
          ) AS rows_with_nonpositive_amount,
          count(*) FILTER (
            WHERE endpoint.side='sender'
              AND source_6=source_8
              AND abs(try_cast(source_5 AS {decimal_type})
                      - try_cast(source_7 AS {decimal_type})) > 0.01
          ) AS same_currency_amount_mismatches,
          count(*) FILTER (
            WHERE endpoint.side='sender'
              AND try_cast(source_0 AS TIMESTAMP) IS NOT NULL
          ) AS valid_timestamps,
          min(try_cast(source_0 AS TIMESTAMP)) FILTER (
            WHERE endpoint.side='sender'
          ) AS min_timestamp,
          max(try_cast(source_0 AS TIMESTAMP)) FILTER (
            WHERE endpoint.side='sender'
          ) AS max_timestamp,
          count(*) FILTER (
            WHERE endpoint.side='sender'
              AND try_cast(endpoint.bank_id AS BIGINT)
                  = try_cast(account_keys."Bank ID" AS BIGINT)
              AND endpoint.account_id=account_keys."Account Number"
          ) AS matched_sender_endpoints,
          count(*) FILTER (
            WHERE endpoint.side='receiver'
              AND try_cast(endpoint.bank_id AS BIGINT)
                  = try_cast(account_keys."Bank ID" AS BIGINT)
              AND endpoint.account_id=account_keys."Account Number"
          ) AS matched_receiver_endpoints,
          count(*) FILTER (
            WHERE endpoint.side='sender' AND account_keys."Account Number" IS NULL
          ) AS unmatched_sender_endpoints,
          count(*) FILTER (
            WHERE endpoint.side='receiver' AND account_keys."Account Number" IS NULL
          ) AS unmatched_receiver_endpoints
        FROM {source}
        CROSS JOIN LATERAL (VALUES
          ('sender', source_1, source_2),
          ('receiver', source_3, source_4)
        ) AS endpoint(side, bank_id, account_id)
        LEFT JOIN source_accounts AS account_keys
          ON try_cast(endpoint.bank_id AS BIGINT)
             = try_cast(account_keys."Bank ID" AS BIGINT)
         AND endpoint.account_id=account_keys."Account Number"
        """,
    )
    expected = {
        "transaction_count": 5_078_345,
        "normal_count": 5_073_168,
        "laundering_count": 5_177,
        "invalid_labels": 0,
        "invalid_timestamps": 0,
        "invalid_amounts": 0,
        "rows_with_missing_values": 0,
        "matched_sender_endpoints": 5_078_345,
        "matched_receiver_endpoints": 5_078_345,
        "unmatched_sender_endpoints": 0,
        "unmatched_receiver_endpoints": 0,
    }
    failures = {
        name: {"expected": value, "actual": source_summary.get(name)}
        for name, value in expected.items()
        if source_summary.get(name) != value
    }
    if failures:
        raise ValueError(
            f"Transaction count, data quality, or account linkage preflight failed: "
            f"{failures!r}; observed={source_summary!r}"
        )
    return account_stats, source_summary


def export_staging(
    connection: duckdb.DuckDBPyConnection,
    transaction_source: str,
    source_digest: str,
    decimal_type: str,
    staging_dir: Path,
) -> tuple[Path, Path]:
    transaction_staging = staging_dir / "transactions.parquet"
    accounts_staging = staging_dir / "accounts.parquet"

    connection.execute(
        f"""
        COPY (
          SELECT
            sha256({sql_string('sha256:' + source_digest + ':')}
                   || CAST(source_row_position AS VARCHAR)) AS transaction_id,
            CAST(source_0 AS TIMESTAMP) AS timestamp,
            source_1 AS sender_bank_id,
            source_2 AS sender_account_id,
            source_3 AS receiver_bank_id,
            source_4 AS receiver_account_id,
            CAST(source_5 AS {decimal_type}) AS amount_received,
            source_6 AS receiving_currency,
            CAST(source_7 AS {decimal_type}) AS amount_paid,
            source_8 AS payment_currency,
            source_9 AS payment_format,
            CAST(source_10 AS INTEGER) AS is_laundering
          FROM {transaction_source}
        )
        TO {sql_string(transaction_staging)}
        (FORMAT PARQUET, COMPRESSION ZSTD)
        """
    )
    connection.execute(
        f"""
        COPY (
          SELECT
            "Bank Name" AS bank_name,
            "Bank ID" AS bank_id,
            "Account Number" AS account_number,
            "Entity ID" AS entity_id,
            "Entity Name" AS entity_name
          FROM source_accounts
        )
        TO {sql_string(accounts_staging)}
        (FORMAT PARQUET, COMPRESSION ZSTD)
        """
    )
    return transaction_staging, accounts_staging


def validate_staging(
    connection: duckdb.DuckDBPyConnection,
    transaction_staging: Path,
    accounts_staging: Path,
) -> tuple[dict[str, Any], dict[str, Any], int, int]:
    transactions = f"read_parquet({sql_string(transaction_staging)})"
    accounts = f"read_parquet({sql_string(accounts_staging)})"
    transaction_columns = [
        "transaction_id",
        "timestamp",
        "sender_bank_id",
        "sender_account_id",
        "receiver_bank_id",
        "receiver_account_id",
        "amount_received",
        "receiving_currency",
        "amount_paid",
        "payment_currency",
        "payment_format",
        "is_laundering",
    ]
    null_expressions = []
    for column in transaction_columns:
        identifier = sql_identifier(column)
        if column in {
            "transaction_id",
            "sender_bank_id",
            "sender_account_id",
            "receiver_bank_id",
            "receiver_account_id",
            "receiving_currency",
            "payment_currency",
            "payment_format",
        }:
            is_null = f"({identifier} IS NULL OR trim({identifier})='')"
        else:
            is_null = f"({identifier} IS NULL)"
        null_expressions.append(
            f"count(*) FILTER (WHERE {is_null}) AS {sql_identifier('missing:' + column)}"
        )
    transaction_stats = scalar_dict(
        connection,
        f"""
        SELECT
          count(*) AS transaction_count,
          count(DISTINCT transaction_id) AS distinct_transaction_ids,
          count(*) FILTER (WHERE is_laundering=0) AS normal_count,
          count(*) FILTER (WHERE is_laundering=1) AS laundering_count,
          count(*) FILTER (
            WHERE is_laundering IS NULL OR is_laundering NOT IN (0,1)
          ) AS invalid_labels,
          min(timestamp) AS min_timestamp,
          max(timestamp) AS max_timestamp,
          {", ".join(null_expressions)}
        FROM {transactions}
        """,
    )
    account_stats = scalar_dict(
        connection,
        f"""
        SELECT
          count(*) AS account_count,
          count(DISTINCT (bank_id, account_number)) AS distinct_account_keys,
          count(*) - count(DISTINCT (bank_id, account_number)) AS duplicate_key_rows,
          count(DISTINCT (try_cast(bank_id AS BIGINT), account_number))
            AS distinct_numeric_account_keys,
          count(*) FILTER (WHERE try_cast(bank_id AS BIGINT) IS NULL)
            AS invalid_bank_ids,
          count(*) FILTER (
            WHERE bank_name IS NULL OR trim(bank_name)=''
               OR bank_id IS NULL OR trim(bank_id)=''
               OR account_number IS NULL OR trim(account_number)=''
               OR entity_id IS NULL OR trim(entity_id)=''
               OR entity_name IS NULL OR trim(entity_name)=''
          ) AS rows_with_missing_values
        FROM {accounts}
        """,
    )
    relation_stats = scalar_dict(
        connection,
        f"""
        SELECT
          count(*) FILTER (
            WHERE endpoint.side='sender' AND account.account_number IS NOT NULL
          ) AS matched_sender_endpoints,
          count(*) FILTER (
            WHERE endpoint.side='receiver' AND account.account_number IS NOT NULL
          ) AS matched_receiver_endpoints,
          count(*) FILTER (
            WHERE endpoint.side='sender' AND account.account_number IS NULL
          ) AS unmatched_sender_endpoints,
          count(*) FILTER (
            WHERE endpoint.side='receiver' AND account.account_number IS NULL
          ) AS unmatched_receiver_endpoints
        FROM {transactions} AS t
        CROSS JOIN LATERAL (VALUES
          ('sender', t.sender_bank_id, t.sender_account_id),
          ('receiver', t.receiver_bank_id, t.receiver_account_id)
        ) AS endpoint(side, bank_id, account_number)
        LEFT JOIN {accounts} AS account
          ON try_cast(endpoint.bank_id AS BIGINT)
             = try_cast(account.bank_id AS BIGINT)
         AND endpoint.account_number=account.account_number
        """,
    )
    business_columns = [column for column in transaction_columns if column != "transaction_id"]
    duplicate_stats = connection.execute(
        f"""
        SELECT coalesce(sum(row_count-1), 0) AS exact_duplicate_extra_rows,
               count(*) AS exact_duplicate_groups
        FROM (
          SELECT count(*) AS row_count
          FROM {transactions}
          GROUP BY {", ".join(sql_identifier(column) for column in business_columns)}
          HAVING count(*) > 1
        ) AS duplicate_groups
        """
    ).fetchone()
    failures: dict[str, Any] = {}
    expected_transaction_stats = {
        "transaction_count": 5_078_345,
        "distinct_transaction_ids": 5_078_345,
        "normal_count": 5_073_168,
        "laundering_count": 5_177,
        "invalid_labels": 0,
    }
    for name, expected in expected_transaction_stats.items():
        if transaction_stats[name] != expected:
            failures[name] = {"expected": expected, "actual": transaction_stats[name]}
    expected_account_stats = {
        "account_count": 518_581,
        "distinct_account_keys": 518_581,
        "duplicate_key_rows": 0,
        "distinct_numeric_account_keys": 518_581,
        "invalid_bank_ids": 0,
        "rows_with_missing_values": 0,
    }
    for name, expected in expected_account_stats.items():
        if account_stats[name] != expected:
            failures[f"accounts.{name}"] = {
                "expected": expected,
                "actual": account_stats[name],
            }
    for name in (
        "unmatched_sender_endpoints",
        "unmatched_receiver_endpoints",
    ):
        if relation_stats[name] != 0:
            failures[name] = {"expected": 0, "actual": relation_stats[name]}
    for name, value in transaction_stats.items():
        if name.startswith("missing:") and value != 0:
            failures[name] = {"expected": 0, "actual": value}
    if failures:
        raise ValueError(
            f"Staging validation failed; outputs will not be published: "
            f"{failures!r}"
        )

    return (
        transaction_stats,
        {**account_stats, **relation_stats},
        duplicate_stats[0],
        duplicate_stats[1],
    )


def describe_parquet(
    connection: duckdb.DuckDBPyConnection, path: Path
) -> list[tuple[Any, ...]]:
    return connection.execute(
        f"DESCRIBE SELECT * FROM read_parquet({sql_string(path)})"
    ).fetchall()


def main() -> None:
    started = time.perf_counter()
    verify_header(TRANSACTIONS_INPUT, TRANSACTION_HEADER)
    verify_header(ACCOUNTS_INPUT, ACCOUNT_HEADER)
    source_digest = file_sha256(TRANSACTIONS_INPUT)

    WORK.mkdir(parents=True, exist_ok=True)
    staging_root = Path(tempfile.mkdtemp(prefix="FraudLens_cleaning_", dir=WORK))
    transaction_staging = staging_root / "transactions.parquet"
    accounts_staging = staging_root / "accounts.parquet"
    spill_directory = staging_root / "duckdb_spill"
    spill_directory.mkdir()

    try:
        connection = duckdb.connect()
        try:
            connection.execute("SET threads=2")
            connection.execute("SET memory_limit='2GB'")
            connection.execute("SET preserve_insertion_order=false")
            connection.execute(
                f"SET temp_directory = {sql_string(spill_directory)}"
            )
            transaction_source = read_transaction_source(TRANSACTIONS_INPUT)
            precision, scale, decimal_shape = infer_decimal_type(
                connection, transaction_source
            )
            decimal_type = f"DECIMAL({precision},{scale})"
            account_source_stats, source_stats = validate_source(
                connection, transaction_source, decimal_type
            )
            transaction_staging, accounts_staging = export_staging(
                connection,
                transaction_source,
                source_digest,
                decimal_type,
                staging_root,
            )
            (
                transaction_stats,
                account_and_relation_stats,
                duplicate_extra_rows,
                duplicate_groups,
            ) = validate_staging(
                connection, transaction_staging, accounts_staging
            )
            transaction_schema = describe_parquet(connection, transaction_staging)
            accounts_schema = describe_parquet(connection, accounts_staging)
        finally:
            connection.close()

        OUTPUT.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(transaction_staging, TRANSACTION_OUTPUT)
        shutil.copyfile(accounts_staging, ACCOUNTS_OUTPUT)

        report = {
            "status": "success",
            "source_transaction_sha256": source_digest,
            "transaction_decimal_type": decimal_type,
            "decimal_source_shape": decimal_shape,
            "source_preflight": source_stats,
            "source_account_preflight": account_source_stats,
            "transactions": transaction_stats,
            "accounts_and_relationships": account_and_relation_stats,
            "exact_duplicate_extra_rows": duplicate_extra_rows,
            "exact_duplicate_groups": duplicate_groups,
            "transaction_schema": [
                {"column": row[0], "type": row[1]} for row in transaction_schema
            ],
            "account_schema": [
                {"column": row[0], "type": row[1]} for row in accounts_schema
            ],
            "outputs": {
                str(Path("data") / TRANSACTION_OUTPUT.relative_to(DATA)): {
                    "bytes": TRANSACTION_OUTPUT.stat().st_size
                },
                str(Path("data") / ACCOUNTS_OUTPUT.relative_to(DATA)): {
                    "bytes": ACCOUNTS_OUTPUT.stat().st_size
                },
            },
            "execution_seconds": round(time.perf_counter() - started, 2),
        }
        print(json.dumps(report, indent=2, default=str))
    finally:
        shutil.rmtree(staging_root)


if __name__ == "__main__":
    main()

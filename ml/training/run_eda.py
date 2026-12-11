"""Canonical identity validation and DuckDB-backed exploratory analysis."""

from __future__ import annotations

import json
import shutil
import tempfile
import sys
import time
from pathlib import Path
from typing import Any

import duckdb

try:
    from .account_identity import (
        canonical_account_key_sql,
        normalized_bank_id_sql,
    )
except ImportError:
    from account_identity import canonical_account_key_sql, normalized_bank_id_sql


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from fraudlens.config import get_settings  # noqa: E402

DATA = get_settings().data_dir
WORK = get_settings().work_dir
TRANSACTIONS = DATA / "processed" / "transactions.parquet"
ACCOUNTS = DATA / "processed" / "accounts.parquet"
FIGURES = ROOT / "docs" / "data" / "figures"
REPORT = ROOT / "docs" / "data" / "eda_report.md"
EXPECTED_TRANSACTIONS = 5_078_345
EXPECTED_ACCOUNTS = 518_581
# Last day of the dense observation period; later days form the sparse tail.
PRIMARY_END = "2022-09-10"


def quote_sql_string(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def dict_rows(connection: duckdb.DuckDBPyConnection, query: str) -> list[dict[str, Any]]:
    result = connection.execute(query)
    names = [column[0] for column in result.description]
    return [dict(zip(names, row)) for row in result.fetchall()]


def one_row(connection: duckdb.DuckDBPyConnection, query: str) -> dict[str, Any]:
    result = connection.execute(query)
    return dict(zip((column[0] for column in result.description), result.fetchone()))


def validate_identity(connection: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    accounts_path = quote_sql_string(ACCOUNTS)
    transactions_path = quote_sql_string(TRANSACTIONS)
    bank = normalized_bank_id_sql("bank_id")
    key = canonical_account_key_sql("bank_id", "account_number")
    connection.execute(
        f"""
        CREATE TEMP TABLE canonical_accounts AS
        SELECT bank_name, bank_id, account_number, entity_id, entity_name,
               {bank} AS normalized_bank_id,
               {key} AS canonical_account_key
        FROM read_parquet({accounts_path})
        """
    )
    accounts = one_row(
        connection,
        """
        SELECT
          count(*) AS account_rows,
          count(DISTINCT canonical_account_key) AS distinct_canonical_keys,
          count(*) - count(DISTINCT canonical_account_key) AS duplicate_canonical_key_rows,
          count(*) FILTER (
            WHERE NOT regexp_full_match(bank_id, '[0-9]+')
          ) AS invalid_bank_ids,
          count(*) FILTER (
            WHERE bank_id IS NULL OR account_number IS NULL
          ) AS null_identity_fields
        FROM canonical_accounts
        """,
    )
    collisions = one_row(
        connection,
        """
        SELECT count(*) AS collision_groups,
               coalesce(sum(source_forms), 0) AS affected_account_rows
        FROM (
          SELECT normalized_bank_id, account_number,
                 count(DISTINCT bank_id) AS source_forms
          FROM canonical_accounts
          GROUP BY normalized_bank_id, account_number
          HAVING count(DISTINCT bank_id) > 1
        )
        """,
    )
    endpoint_bank = normalized_bank_id_sql("bank_id")
    endpoint_key = canonical_account_key_sql("bank_id", "account_number")
    endpoints_sql = f"""
        SELECT 'sender' AS role, sender_bank_id AS bank_id,
               sender_account_id AS account_number
        FROM read_parquet({transactions_path})
        UNION ALL
        SELECT 'receiver', receiver_bank_id, receiver_account_id
        FROM read_parquet({transactions_path})
    """
    connection.execute(
        f"""
        CREATE TEMP TABLE canonical_endpoints AS
        SELECT role, bank_id, account_number,
               {endpoint_bank} AS normalized_bank_id,
               {endpoint_key} AS canonical_account_key
        FROM ({endpoints_sql})
        """
    )
    endpoint_stats = one_row(
        connection,
        """
        SELECT count(*) AS endpoint_rows,
               count(*) FILTER (WHERE NOT regexp_full_match(bank_id, '[0-9]+'))
                 AS invalid_endpoint_bank_ids,
               count(*) FILTER (WHERE bank_id IS NULL OR account_number IS NULL)
                 AS null_endpoint_identity_fields
        FROM canonical_endpoints
        """,
    )
    resolution = one_row(
        connection,
        """
        SELECT
          count(*) FILTER (WHERE endpoint.role='sender') AS sender_endpoints,
          count(*) FILTER (
            WHERE endpoint.role='sender' AND account.canonical_account_key IS NOT NULL
          ) AS resolved_sender_endpoints,
          count(*) FILTER (WHERE endpoint.role='receiver') AS receiver_endpoints,
          count(*) FILTER (
            WHERE endpoint.role='receiver' AND account.canonical_account_key IS NOT NULL
          ) AS resolved_receiver_endpoints,
          count(*) FILTER (
            WHERE account.canonical_account_key IS NULL
          ) AS unmatched_endpoints,
          count(*) FILTER (
            WHERE account.canonical_account_key IS NOT NULL
              AND endpoint.bank_id <> account.bank_id
          ) AS raw_bank_id_format_mismatches
        FROM canonical_endpoints endpoint
        LEFT JOIN canonical_accounts account
          ON endpoint.canonical_account_key=account.canonical_account_key
        """,
    )
    failures: dict[str, Any] = {}
    if accounts["account_rows"] != EXPECTED_ACCOUNTS:
        failures["account_rows"] = accounts["account_rows"]
    if accounts["distinct_canonical_keys"] != accounts["account_rows"]:
        failures["canonical_key_collisions"] = collisions
    for metric in (
        "invalid_bank_ids",
        "null_identity_fields",
        "duplicate_canonical_key_rows",
    ):
        if accounts[metric] != 0:
            failures[metric] = accounts[metric]
    for metric in (
        "invalid_endpoint_bank_ids",
        "null_endpoint_identity_fields",
    ):
        if endpoint_stats[metric] != 0:
            failures[metric] = endpoint_stats[metric]
    if resolution["unmatched_endpoints"] != 0:
        failures["unmatched_endpoints"] = resolution["unmatched_endpoints"]
    if resolution["sender_endpoints"] != EXPECTED_TRANSACTIONS:
        failures["sender_endpoint_count"] = resolution["sender_endpoints"]
    if resolution["receiver_endpoints"] != EXPECTED_TRANSACTIONS:
        failures["receiver_endpoint_count"] = resolution["receiver_endpoints"]
    if failures:
        raise ValueError(
            "Canonical identity validation failed; EDA stopped without merging "
            f"accounts: {failures!r}"
        )
    return {
        "accounts": accounts,
        "canonical_collision_check": collisions,
        "endpoints": endpoint_stats,
        "resolution": resolution,
    }


def aggregate_eda(connection: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    tx = f"read_parquet({quote_sql_string(TRANSACTIONS)})"
    sender_bank = normalized_bank_id_sql("sender_bank_id")
    receiver_bank = normalized_bank_id_sql("receiver_bank_id")
    sender_key = canonical_account_key_sql("sender_bank_id", "sender_account_id")
    receiver_key = canonical_account_key_sql("receiver_bank_id", "receiver_account_id")

    class_distribution = dict_rows(
        connection,
        f"""
        SELECT is_laundering, count(*) AS transactions,
               count(*) FILTER (WHERE is_laundering=1) AS positives
        FROM {tx}
        GROUP BY is_laundering ORDER BY is_laundering
        """,
    )
    daily = dict_rows(
        connection,
        f"""
        SELECT CAST(timestamp AS DATE) AS day, count(*) AS transactions,
               sum(is_laundering) AS positives,
               100.0 * sum(is_laundering) / count(*) AS laundering_rate_pct
        FROM {tx}
        GROUP BY day ORDER BY day
        """,
    )
    hourly = dict_rows(
        connection,
        f"""
        SELECT extract(hour FROM timestamp)::INTEGER AS hour,
               count(*) AS transactions, sum(is_laundering) AS positives,
               100.0 * sum(is_laundering) / count(*) AS laundering_rate_pct
        FROM {tx}
        GROUP BY hour ORDER BY hour
        """,
    )
    payment_format = dict_rows(
        connection,
        f"""
        SELECT payment_format, count(*) AS transactions,
               sum(is_laundering) AS positives,
               100.0 * sum(is_laundering) / count(*) AS laundering_rate_pct
        FROM {tx}
        GROUP BY payment_format ORDER BY transactions DESC
        """,
    )
    currency_amounts = dict_rows(
        connection,
        f"""
        SELECT amount.side, amount.currency, is_laundering,
               count(*) AS transactions,
               min(amount.value) AS minimum,
               approx_quantile(amount.value, 0.5) AS median_approx,
               avg(amount.value) AS mean,
               max(amount.value) AS maximum
        FROM {tx}
        CROSS JOIN LATERAL (VALUES
          ('received', receiving_currency, amount_received),
          ('paid', payment_currency, amount_paid)
        ) AS amount(side, currency, value)
        GROUP BY amount.side, amount.currency, is_laundering
        ORDER BY amount.side, amount.currency, is_laundering
        """,
    )
    currency_counts: dict[tuple[str, str], dict[str, int]] = {}
    for row in currency_amounts:
        counts = currency_counts.setdefault(
            (row["side"], row["currency"]), {"transactions": 0, "positives": 0}
        )
        counts["transactions"] += row["transactions"]
        if row["is_laundering"] == 1:
            counts["positives"] += row["transactions"]
    currency_label_counts = [
        {
            "side": side,
            "currency": currency,
            **counts,
            "laundering_rate_pct": 100.0
            * counts["positives"]
            / counts["transactions"],
        }
        for (side, currency), counts in sorted(currency_counts.items())
    ]
    behavior = dict_rows(
        connection,
        f"""
        SELECT
          CASE WHEN {sender_bank}={receiver_bank}
               THEN 'same bank' ELSE 'cross bank' END AS bank_relationship,
          CASE WHEN {sender_key}={receiver_key}
               THEN 'same account' ELSE 'different accounts' END AS account_relationship,
          count(*) AS transactions, sum(is_laundering) AS positives,
          100.0 * sum(is_laundering) / count(*) AS laundering_rate_pct
        FROM {tx}
        GROUP BY bank_relationship, account_relationship
        ORDER BY bank_relationship, account_relationship
        """,
    )

    connection.execute(
        f"""
        CREATE TEMP TABLE account_flows AS
        SELECT {sender_key} AS sender_key, {receiver_key} AS receiver_key
        FROM {tx}
        """
    )
    connection.execute(
        """
        CREATE TEMP TABLE account_activity AS
        WITH frequency AS (
          SELECT account_key,
                 sum(sender_count)::BIGINT AS sent_transactions,
                 sum(receiver_count)::BIGINT AS received_transactions
          FROM (
            SELECT sender_key AS account_key, count(*) AS sender_count, 0 AS receiver_count
            FROM account_flows GROUP BY sender_key
            UNION ALL
            SELECT receiver_key, 0, count(*)
            FROM account_flows GROUP BY receiver_key
          )
          GROUP BY account_key
        ), unique_pairs AS (
          SELECT sender_key AS account_key, receiver_key AS counterparty_key
          FROM account_flows WHERE sender_key <> receiver_key
          UNION
          SELECT receiver_key, sender_key
          FROM account_flows WHERE sender_key <> receiver_key
        ), counterparties AS (
          SELECT account_key, count(*)::BIGINT AS distinct_counterparties
          FROM unique_pairs GROUP BY account_key
        ), accounts AS (
          SELECT canonical_account_key AS account_key,
                 bank_id, account_number
          FROM canonical_accounts
        )
        SELECT accounts.account_key, accounts.bank_id, accounts.account_number,
               coalesce(frequency.sent_transactions, 0)::BIGINT AS sent_transactions,
               coalesce(frequency.received_transactions, 0)::BIGINT
                 AS received_transactions,
               coalesce(counterparties.distinct_counterparties, 0)::BIGINT
                 AS distinct_counterparties
        FROM accounts
        LEFT JOIN frequency USING (account_key)
        LEFT JOIN counterparties USING (account_key)
        """
    )
    frequency_summary = dict_rows(
        connection,
        """
        SELECT role, count(*) AS accounts,
               sum(transaction_count) AS total_endpoint_transactions,
               approx_quantile(transaction_count, 0.5) AS median_transactions,
               approx_quantile(transaction_count, 0.9) AS p90_transactions,
               approx_quantile(transaction_count, 0.99) AS p99_transactions,
               max(transaction_count) AS maximum_transactions
        FROM (
          SELECT 'sender' AS role, sent_transactions AS transaction_count
          FROM account_activity
          UNION ALL
          SELECT 'receiver', received_transactions FROM account_activity
        )
        GROUP BY role ORDER BY role
        """,
    )
    frequency_histogram = dict_rows(
        connection,
        """
        SELECT role, bucket, count(*) AS accounts
        FROM (
          SELECT role,
            CASE
              WHEN transaction_count=0 THEN '0'
              WHEN transaction_count=1 THEN '1'
              WHEN transaction_count<5 THEN '2-4'
              WHEN transaction_count<10 THEN '5-9'
              WHEN transaction_count<25 THEN '10-24'
              WHEN transaction_count<50 THEN '25-49'
              WHEN transaction_count<100 THEN '50-99'
              WHEN transaction_count<250 THEN '100-249'
              WHEN transaction_count<500 THEN '250-499'
              ELSE '500+'
            END AS bucket
          FROM (
            SELECT 'sender' AS role, sent_transactions AS transaction_count
            FROM account_activity
            UNION ALL
            SELECT 'receiver', received_transactions FROM account_activity
          )
        )
        GROUP BY role, bucket ORDER BY role,
          CASE bucket WHEN '0' THEN 0 WHEN '1' THEN 1 WHEN '2-4' THEN 2
          WHEN '5-9' THEN 3 WHEN '10-24' THEN 4 WHEN '25-49' THEN 5
          WHEN '50-99' THEN 6 WHEN '100-249' THEN 7 WHEN '250-499' THEN 8
          ELSE 9 END
        """,
    )
    account_summary = one_row(
        connection,
        """
        SELECT count(*) AS accounts,
               count(*) FILTER (WHERE sent_transactions=0) AS never_senders,
               count(*) FILTER (WHERE received_transactions=0) AS never_receivers,
               approx_quantile(distinct_counterparties, 0.5) AS median_counterparties,
               approx_quantile(distinct_counterparties, 0.9) AS p90_counterparties,
               approx_quantile(distinct_counterparties, 0.99) AS p99_counterparties,
               max(distinct_counterparties) AS maximum_counterparties
        FROM account_activity
        """,
    )
    top_senders = dict_rows(
        connection,
        """
        SELECT bank_id, account_number, sent_transactions, received_transactions,
               distinct_counterparties
        FROM account_activity ORDER BY sent_transactions DESC, account_key LIMIT 10
        """,
    )
    top_receivers = dict_rows(
        connection,
        """
        SELECT bank_id, account_number, sent_transactions, received_transactions,
               distinct_counterparties
        FROM account_activity ORDER BY received_transactions DESC, account_key LIMIT 10
        """,
    )
    top_counterparties = dict_rows(
        connection,
        """
        SELECT bank_id, account_number, sent_transactions, received_transactions,
               distinct_counterparties
        FROM account_activity
        ORDER BY distinct_counterparties DESC, account_key LIMIT 10
        """,
    )
    split = dict_rows(
        connection,
        f"""
        SELECT CASE
                 WHEN CAST(timestamp AS DATE) < DATE '2022-09-08' THEN 'train window'
                 WHEN CAST(timestamp AS DATE) < DATE '2022-09-09' THEN 'validation window'
                 WHEN CAST(timestamp AS DATE) <= DATE '{PRIMARY_END}' THEN 'test window'
                 ELSE 'tail stress window'
               END AS chronological_window,
               min(CAST(timestamp AS DATE)) AS start_day,
               max(CAST(timestamp AS DATE)) AS end_day,
               count(*) AS transactions, sum(is_laundering) AS positives,
               100.0 * sum(is_laundering) / count(*) AS laundering_rate_pct
        FROM {tx}
        GROUP BY chronological_window
        ORDER BY CASE chronological_window WHEN 'train window' THEN 1
          WHEN 'validation window' THEN 2 WHEN 'test window' THEN 3 ELSE 4 END
        """,
    )

    # Review findings: sparse-tail composition, payment-format rates without the
    # tail, hour-0 timestamp concentration, and payment-format/currency alignment.
    tail_by_format = dict_rows(
        connection,
        f"""
        SELECT payment_format, count(*) AS transactions,
               sum(is_laundering) AS positives
        FROM {tx}
        WHERE CAST(timestamp AS DATE) > DATE '{PRIMARY_END}'
        GROUP BY payment_format ORDER BY transactions DESC
        """,
    )
    payment_format_primary = dict_rows(
        connection,
        f"""
        SELECT payment_format, count(*) AS transactions,
               sum(is_laundering) AS positives,
               100.0 * sum(is_laundering) / count(*) AS laundering_rate_pct
        FROM {tx}
        WHERE CAST(timestamp AS DATE) <= DATE '{PRIMARY_END}'
        GROUP BY payment_format ORDER BY transactions DESC
        """,
    )
    hour_zero = one_row(
        connection,
        f"""
        SELECT count(*) FILTER (WHERE extract(hour FROM timestamp)=0) AS hour_zero,
               count(*) FILTER (WHERE extract(hour FROM timestamp)=0
                                  AND extract(minute FROM timestamp)=0
                                  AND extract(second FROM timestamp)=0) AS exact_midnight,
               count(*) FILTER (WHERE extract(hour FROM timestamp)<>0) / 23.0
                 AS mean_other_hour
        FROM {tx}
        """,
    )
    hour_zero_by_format = dict_rows(
        connection,
        f"""
        SELECT payment_format,
               count(*) FILTER (WHERE extract(hour FROM timestamp)=0) AS hour_zero,
               count(*) FILTER (WHERE extract(hour FROM timestamp)<>0) / 23.0
                 AS mean_other_hour,
               count(*) FILTER (WHERE extract(hour FROM timestamp)=0
                                  AND is_laundering=1) AS hour_zero_positives
        FROM {tx}
        GROUP BY payment_format ORDER BY hour_zero DESC
        """,
    )
    bitcoin_alignment = dict_rows(
        connection,
        f"""
        SELECT payment_format='Bitcoin' AS bitcoin_format,
               payment_currency='Bitcoin' AS bitcoin_paid,
               receiving_currency='Bitcoin' AS bitcoin_received,
               count(*) AS transactions, sum(is_laundering) AS positives
        FROM {tx}
        WHERE payment_format='Bitcoin' OR payment_currency='Bitcoin'
           OR receiving_currency='Bitcoin'
        GROUP BY ALL ORDER BY transactions DESC
        """,
    )
    bank_id_padding = one_row(
        connection,
        f"""
        SELECT
          (SELECT count(*) FROM {tx} WHERE sender_bank_id LIKE '0%')
          + (SELECT count(*) FROM {tx} WHERE receiver_bank_id LIKE '0%')
            AS zero_prefixed_endpoints,
          (SELECT count(*) FROM read_parquet({quote_sql_string(ACCOUNTS)})
             WHERE bank_id LIKE '0%') AS zero_prefixed_account_bank_ids
        """,
    )

    return {
        "class_distribution": class_distribution,
        "daily": daily,
        "hourly": hourly,
        "payment_format": payment_format,
        "currency_amounts": currency_amounts,
        "currency_label_counts": currency_label_counts,
        "bank_account_behavior": behavior,
        "frequency_summary": frequency_summary,
        "frequency_histogram": frequency_histogram,
        "account_summary": account_summary,
        "top_senders": top_senders,
        "top_receivers": top_receivers,
        "top_counterparties": top_counterparties,
        "chronological_split": split,
        "tail_by_format": tail_by_format,
        "payment_format_primary": payment_format_primary,
        "hour_zero": hour_zero,
        "hour_zero_by_format": hour_zero_by_format,
        "bitcoin_alignment": bitcoin_alignment,
        "bank_id_padding": bank_id_padding,
    }


def write_figures(results: dict[str, Any]) -> list[str]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import pandas as pd

    FIGURES.mkdir(parents=True, exist_ok=True)
    generated: list[str] = []
    plt.rcParams.update({"figure.dpi": 120, "savefig.dpi": 140})

    class_frame = pd.DataFrame(results["class_distribution"])
    labels = ["Normal" if row == 0 else "Laundering" for row in class_frame["is_laundering"]]
    fig, axis = plt.subplots(figsize=(6, 4))
    bars = axis.bar(labels, class_frame["transactions"], color=["#3977a8", "#bd4b4b"])
    axis.set_yscale("log")
    axis.set_title("Transaction class distribution")
    axis.set_ylabel("Transactions (log scale)")
    for bar, count in zip(bars, class_frame["transactions"]):
        axis.text(bar.get_x() + bar.get_width() / 2, count, f"{count:,}", ha="center", va="bottom")
    fig.tight_layout()
    fig.savefig(FIGURES / "class_imbalance.png")
    plt.close(fig)
    generated.append("class_imbalance.png")

    daily = pd.DataFrame(results["daily"])
    daily["day"] = pd.to_datetime(daily["day"])
    fig, axis = plt.subplots(figsize=(10, 4))
    axis.bar(daily["day"], daily["transactions"], color="#3977a8", label="Transactions")
    axis.set_title("Daily transaction activity")
    axis.set_xlabel("Date")
    axis.set_ylabel("Transactions")
    axis.tick_params(axis="x", rotation=45)
    fig.tight_layout()
    fig.savefig(FIGURES / "daily_transaction_activity.png")
    plt.close(fig)
    generated.append("daily_transaction_activity.png")

    payment = pd.DataFrame(results["payment_format"])
    fig, axis = plt.subplots(figsize=(9, 4.5))
    axis.bar(payment["payment_format"], payment["laundering_rate_pct"], color="#bd4b4b")
    axis.set_title("Laundering rate by payment format")
    axis.set_xlabel("Payment format")
    axis.set_ylabel("Laundering transactions (%)")
    axis.tick_params(axis="x", rotation=35)
    fig.tight_layout()
    fig.savefig(FIGURES / "payment_format_laundering_rate.png")
    plt.close(fig)
    generated.append("payment_format_laundering_rate.png")

    hourly = pd.DataFrame(results["hourly"])
    fig, axis = plt.subplots(figsize=(9, 4))
    axis.bar(hourly["hour"], hourly["positives"], color="#bd4b4b", label="Laundering")
    axis.set_title("Laundering transactions by hour of day")
    axis.set_xlabel("Hour of day")
    axis.set_ylabel("Laundering transactions")
    axis.set_xticks(range(24))
    fig.tight_layout()
    fig.savefig(FIGURES / "hourly_laundering_activity.png")
    plt.close(fig)
    generated.append("hourly_laundering_activity.png")

    amounts = pd.DataFrame(results["currency_amounts"])
    currencies = sorted(amounts["currency"].unique())
    columns = 3
    rows = (len(currencies) + columns - 1) // columns
    fig, axes = plt.subplots(rows, columns, figsize=(15, 3.2 * rows), squeeze=False)
    for axis, currency in zip(axes.flat, currencies):
        frame = amounts[amounts["currency"] == currency]
        positions = [0, 1, 2, 3]
        labels = ["Recv N", "Recv L", "Paid N", "Paid L"]
        medians = []
        colors = []
        for side in ("received", "paid"):
            for label in (0, 1):
                matched = frame[
                    (frame["side"] == side) & (frame["is_laundering"] == label)
                ]
                medians.append(float(matched.iloc[0]["median_approx"]) if not matched.empty else 0)
                colors.append("#3977a8" if label == 0 else "#bd4b4b")
        axis.bar(positions, medians, color=colors)
        axis.set_xticks(positions, labels, rotation=25)
        axis.set_title(currency)
        axis.set_ylabel("Approx. median amount")
        axis.ticklabel_format(axis="y", style="plain")
    for axis in axes.flat[len(currencies) :]:
        axis.set_visible(False)
    fig.suptitle(
        "Approximate median paid/received amounts by currency and class\n"
        "(N=normal, L=laundering; separate currency panels)",
        y=1.002,
    )
    fig.tight_layout()
    fig.savefig(FIGURES / "currency_amount_comparisons.png", bbox_inches="tight")
    plt.close(fig)
    generated.append("currency_amount_comparisons.png")

    histogram = pd.DataFrame(results["frequency_histogram"])
    bucket_order = ["0", "1", "2-4", "5-9", "10-24", "25-49", "50-99", "100-249", "250-499", "500+"]
    pivot = histogram.pivot(index="bucket", columns="role", values="accounts").reindex(bucket_order).fillna(0)
    fig, axis = plt.subplots(figsize=(10, 4.5))
    pivot.plot(kind="bar", ax=axis, color=["#3977a8", "#e39c37"])
    axis.set_title("Account transaction frequency distribution")
    axis.set_xlabel("Transactions per account")
    axis.set_ylabel("Accounts")
    axis.legend(title="Endpoint role")
    fig.tight_layout()
    fig.savefig(FIGURES / "account_transaction_frequency.png")
    plt.close(fig)
    generated.append("account_transaction_frequency.png")
    return generated


def pct(value: Any) -> str:
    return f"{float(value):.4f}%"


def format_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    lines.extend("| " + " | ".join(str(value) for value in row) + " |" for row in rows)
    return "\n".join(lines)


def write_report(
    results: dict[str, Any],
    identity: dict[str, Any],
    figures: list[str],
    execution_seconds: float,
) -> None:
    classes = results["class_distribution"]
    total = sum(row["transactions"] for row in classes)
    positives = sum(row["positives"] for row in classes)
    normal = total - positives
    payment_rows = [
        [
            row["payment_format"],
            f'{row["transactions"]:,}',
            f'{row["positives"]:,}',
            pct(row["laundering_rate_pct"]),
        ]
        for row in results["payment_format"]
    ]
    daily_rows = [
        [
            row["day"],
            f'{row["transactions"]:,}',
            f'{row["positives"]:,}',
            pct(row["laundering_rate_pct"]),
        ]
        for row in results["daily"]
    ]
    hourly_rows = [
        [
            row["hour"],
            f'{row["transactions"]:,}',
            f'{row["positives"]:,}',
            pct(row["laundering_rate_pct"]),
        ]
        for row in results["hourly"]
    ]
    behavior_rows = [
        [
            row["bank_relationship"],
            row["account_relationship"],
            f'{row["transactions"]:,}',
            f'{row["positives"]:,}',
            pct(row["laundering_rate_pct"]),
        ]
        for row in results["bank_account_behavior"]
    ]
    amount_rows = [
        [
            row["side"],
            row["currency"],
            row["is_laundering"],
            f'{row["transactions"]:,}',
            str(row["minimum"]),
            str(row["median_approx"]),
            f'{float(row["mean"]):.6f}',
            str(row["maximum"]),
        ]
        for row in results["currency_amounts"]
    ]
    currency_rate_rows = [
        [
            row["side"],
            row["currency"],
            f'{row["transactions"]:,}',
            f'{row["positives"]:,}',
            pct(row["laundering_rate_pct"]),
        ]
        for row in results["currency_label_counts"]
    ]
    split_rows = [
        [
            row["chronological_window"],
            row["start_day"],
            row["end_day"],
            f'{row["transactions"]:,}',
            f'{row["positives"]:,}',
            pct(row["laundering_rate_pct"]),
        ]
        for row in results["chronological_split"]
    ]
    frequency_rows = [
        [
            row["role"],
            f'{row["accounts"]:,}',
            f'{row["median_transactions"]:,}',
            f'{row["p90_transactions"]:,}',
            f'{row["p99_transactions"]:,}',
            f'{row["maximum_transactions"]:,}',
        ]
        for row in results["frequency_summary"]
    ]
    account_summary = results["account_summary"]
    format_interpretation = [
        row for row in results["payment_format"] if row["transactions"] >= 1_000
    ]
    peak_format = max(format_interpretation, key=lambda row: row["laundering_rate_pct"])
    behavior_interpretation = [
        row for row in results["bank_account_behavior"] if row["transactions"] >= 1_000
    ]
    max_behavior = max(
        behavior_interpretation, key=lambda row: row["laundering_rate_pct"]
    )
    most_active_day = max(results["daily"], key=lambda row: row["transactions"])
    highest_positive_hour = max(results["hourly"], key=lambda row: row["positives"])
    most_active_sender = results["top_senders"][0]
    most_active_receiver = results["top_receivers"][0]
    broadest_counterparty_account = results["top_counterparties"][0]
    split_by_name = {
        row["chronological_window"]: row for row in results["chronological_split"]
    }
    split_volume_note = ", ".join(
        f'{name} {100 * split_by_name[name]["transactions"] / total:.1f}%'
        for name in ("train window", "validation window", "test window", "tail stress window")
    )
    tail_formats = ", ".join(
        f'{row["payment_format"]} {row["transactions"]:,} ({row["positives"]:,} positive)'
        for row in results["tail_by_format"]
    )
    tail_ach = next(
        (r for r in results["tail_by_format"] if r["payment_format"] == "ACH"),
        {"transactions": 0, "positives": 0},
    )
    tail_all_ach = len(results["tail_by_format"]) == 1 and tail_ach["transactions"] > 0
    ach_primary = next(
        r for r in results["payment_format_primary"] if r["payment_format"] == "ACH"
    )
    primary_rows = [
        [
            r["payment_format"],
            f'{r["transactions"]:,}',
            f'{r["positives"]:,}',
            pct(r["laundering_rate_pct"]),
        ]
        for r in results["payment_format_primary"]
    ]
    hz = results["hour_zero"]
    hz_rows = [
        [
            r["payment_format"],
            f'{r["hour_zero"]:,}',
            f'{r["mean_other_hour"]:,.0f}',
            f'{r["hour_zero_positives"]:,}',
        ]
        for r in results["hour_zero_by_format"]
    ]
    btc_rows = [
        [
            "yes" if r["bitcoin_format"] else "no",
            "yes" if r["bitcoin_paid"] else "no",
            "yes" if r["bitcoin_received"] else "no",
            f'{r["transactions"]:,}',
            f'{r["positives"]:,}',
        ]
        for r in results["bitcoin_alignment"]
    ]
    pad = results["bank_id_padding"]
    ach = next(
        row for row in results["payment_format"] if row["payment_format"] == "ACH"
    )
    sparse_tail = [
        row for row in results["daily"] if str(row["day"]) > "2022-09-10"
    ]
    sparse_tail_transactions = sum(row["transactions"] for row in sparse_tail)
    sparse_tail_positives = sum(row["positives"] for row in sparse_tail)
    sparse_tail_rate = (
        100.0 * sparse_tail_positives / sparse_tail_transactions
        if sparse_tail_transactions
        else 0.0
    )

    report = f"""# HI-Small Exploratory Data Analysis

## Scope and method

Analysis used the cleaned Parquet files with DuckDB limited to 2 GB and two threads; temporary spill files were placed on D:. Pandas and Matplotlib were used only for the small aggregate outputs and chart generation. No model was trained, no feature dataset was created, and no raw or cleaned dataset was modified.

The full-period label-based results below are descriptive only. In particular, they must not be used to select features or thresholds using the eventual test period.

## Canonical account identity

Stored bank IDs remain unchanged strings. The padding is systematic, not occasional: {pad["zero_prefixed_endpoints"]:,} transaction endpoints have a zero-prefixed bank ID, versus {pad["zero_prefixed_account_bank_ids"]:,} account-file bank IDs. The observed formatting discrepancy includes transaction bank ID `020` resolving to account-file ID `20` (and similarly `011` to `11`, `012` to `12`). For this dataset the helper removes leading ASCII zeroes from digit-only bank IDs (`"000"` becomes `"0"`), and combines that normalized ID with the original account number in an unambiguous length-prefixed key. Account numbers are not normalized.

- Account records: {identity["accounts"]["account_rows"]:,}; unique canonical keys: {identity["accounts"]["distinct_canonical_keys"]:,}.
- Collision groups caused by normalization: {identity["canonical_collision_check"]["collision_groups"]:,}.
- Sender endpoints resolved: {identity["resolution"]["resolved_sender_endpoints"]:,}/{identity["resolution"]["sender_endpoints"]:,}.
- Receiver endpoints resolved: {identity["resolution"]["resolved_receiver_endpoints"]:,}/{identity["resolution"]["receiver_endpoints"]:,}.
- Endpoint raw bank-ID format mismatches resolved canonically: {identity["resolution"]["raw_bank_id_format_mismatches"]:,}.

The original bank ID and account number remain available in the Parquet files. Identity validation passed without merging distinct account records.

## Class distribution

| Class | Transactions | Share |
|---|---:|---:|
| Normal | {normal:,} | {100 * normal / total:.4f}% |
| Laundering | {positives:,} | {100 * positives / total:.4f}% |
| Total | {total:,} | 100.0000% |

## Daily activity and chronological windows

{format_table(["Date", "Transactions", "Positive count", "Laundering rate"], daily_rows)}

### Illustrative chronological windows

The following contiguous date windows (1-7 September train, 8 September validation, 9-10 September test) are an illustrative split based on transaction timestamps, not on label rates. The sparse tail after {PRIMARY_END} (11-18 September) is kept apart as a "tail stress window" and is not part of the primary benchmark; see the sparse-tail section below.

{format_table(["Window", "Start", "End", "Transactions", "Positive count", "Laundering rate"], split_rows)}

### Sparse tail composition

After {PRIMARY_END}, the tail contains {sparse_tail_transactions:,} transactions by payment format: {tail_formats}. {"Every tail transaction is ACH, so the tail inflates ACH's pooled rate and ACH is the only format observable in that period." if tail_all_ach else "The tail is not exclusively ACH."} ACH's rate on {PRIMARY_END} and earlier is {pct(ach_primary["laundering_rate_pct"])} ({ach_primary["positives"]:,}/{ach_primary["transactions"]:,}), versus {pct(ach["laundering_rate_pct"])} pooled. The tail holds {tail_ach["positives"]:,} of ACH's {ach["positives"]:,} positives ({100 * tail_ach["positives"] / ach["positives"]:.1f}%).

Payment-format rates restricted to {PRIMARY_END} and earlier:

{format_table(["Payment format", "Transactions", "Positive count", "Laundering rate"], primary_rows)}

## Hour-of-day activity

Counts are pooled across observed dates; hour is the source timestamp's wall-clock hour, with no timezone assumed.

{format_table(["Hour", "Transactions", "Positive count", "Laundering rate"], hourly_rows)}

### Hour 0 concentration

Hour 0 holds {hz["hour_zero"]:,} transactions, {hz["hour_zero"] / hz["mean_other_hour"]:.1f}x the mean of the other 23 hours ({hz["mean_other_hour"]:,.0f}); {hz["exact_midnight"]:,} of them are stamped exactly 00:00:00. Only a small share is stamped exactly at midnight, so this is not purely date-only records; the excess is concentrated in particular payment formats (largest in Reinvestment), which suggests batch-style activity early in each day rather than a uniform intraday pattern. The cause is unconfirmed. Hour-0 excess by payment format (expected count is the other-hour mean):

{format_table(["Payment format", "Hour 0 transactions", "Mean per other hour", "Hour 0 positives"], hz_rows)}

An hour-of-day feature would therefore partly duplicate payment format. Treat hour 0 as a distinct "batch-like" indicator or exclude hour-of-day from the first feature set; do not read the low hour-0 laundering rate as a night-time effect.

## Payment format

Rates are shown with both transaction and positive counts. Groups below 1,000 transactions are not used for comparative interpretation.

{format_table(["Payment format", "Transactions", "Positive count", "Laundering rate"], payment_rows)}

Among groups with at least 1,000 transactions, {peak_format["payment_format"]} has the highest observed laundering rate ({pct(peak_format["laundering_rate_pct"])}, {peak_format["positives"]:,}/{peak_format["transactions"]:,}). This is a retrospective description, not a threshold or inference rule.

## Currency-specific amount distributions

Approximate medians are from DuckDB `approx_quantile`. Received and paid amounts are grouped by their matching currencies and class. Currency values must not be pooled or compared as if they shared a unit.

{format_table(["Side", "Currency", "Label", "Transactions", "Min", "Approx. median", "Mean", "Max"], amount_rows)}

Payment format and currency labels are not one-to-one: the Bitcoin payment format and Bitcoin currency overlap only partly (format, paid currency and received currency flags below), so their counts differ by design.

{format_table(["Format is Bitcoin", "Paid in Bitcoin", "Received in Bitcoin", "Transactions", "Positive count"], btc_rows)}

Currency category counts and positive counts (rate estimates with fewer than 1,000 observations are not interpreted):

{format_table(["Side", "Currency", "Transactions", "Positive count", "Laundering rate"], currency_rate_rows)}

## Bank and account relationship behavior

“Same bank” compares normalized bank IDs. “Same account” compares canonical account keys. Counts include positives so small groups can be identified.

{format_table(["Bank relation", "Account relation", "Transactions", "Positive count", "Laundering rate"], behavior_rows)}

Among groups with at least 1,000 transactions, the highest rate is in the {max_behavior["bank_relationship"]} / {max_behavior["account_relationship"]} group ({pct(max_behavior["laundering_rate_pct"])}, {max_behavior["positives"]:,}/{max_behavior["transactions"]:,}). This label-conditioned full-period result is descriptive.

## Account activity and counterparties

Account activity includes all accounts in the accounts file, including those with no transactions for a role. A counterparty is a distinct other canonical account connected by at least one transaction in either direction; self-links are excluded from counterparty counts.

{format_table(["Endpoint role", "Accounts", "Median tx", "P90 tx", "P99 tx", "Maximum tx"], frequency_rows)}

Across {account_summary["accounts"]:,} accounts, distinct-counterparty quantiles were: median {account_summary["median_counterparties"]:,}, P90 {account_summary["p90_counterparties"]:,}, P99 {account_summary["p99_counterparties"]:,}, maximum {account_summary["maximum_counterparties"]:,}. These are full-period retrospective aggregates and are not valid as inference features.

### Highest-frequency senders (descriptive)

{format_table(["Bank ID", "Account", "Sent", "Received", "Counterparties"], [[row["bank_id"], row["account_number"], f'{row["sent_transactions"]:,}', f'{row["received_transactions"]:,}', f'{row["distinct_counterparties"]:,}'] for row in results["top_senders"]])}

### Highest-frequency receivers (descriptive)

{format_table(["Bank ID", "Account", "Sent", "Received", "Counterparties"], [[row["bank_id"], row["account_number"], f'{row["sent_transactions"]:,}', f'{row["received_transactions"]:,}', f'{row["distinct_counterparties"]:,}'] for row in results["top_receivers"]])}

### Most distinct counterparties (descriptive)

{format_table(["Bank ID", "Account", "Sent", "Received", "Counterparties"], [[row["bank_id"], row["account_number"], f'{row["sent_transactions"]:,}', f'{row["received_transactions"]:,}', f'{row["distinct_counterparties"]:,}'] for row in results["top_counterparties"]])}

## Notable aggregate patterns (descriptive)

- ACH contains {ach["positives"]:,}/{positives:,} positives ({100 * ach["positives"] / positives:.2f}% of all positives) at an observed rate of {pct(ach["laundering_rate_pct"])}.
- After 2022-09-10, only {sparse_tail_transactions:,} transactions remain across {len(sparse_tail)} days, of which {sparse_tail_positives:,} are positive ({sparse_tail_rate:.2f}%); this follows daily rates below 0.22% on the earlier dates. The sharp shift and low tail volume warrant investigation as possible data-construction or coverage artifacts before temporal evaluation.
- The busiest day was {most_active_day["day"]}: {most_active_day["transactions"]:,} transactions, including {most_active_day["positives"]:,} positives ({pct(most_active_day["laundering_rate_pct"])}).
- Hour 00 holds {hz["hour_zero"]:,} transactions, far above any other hour, driven mainly by Reinvestment; see the hour-0 section.
- Hour {highest_positive_hour["hour"]:02d}:00 had the largest positive count ({highest_positive_hour["positives"]:,} of {highest_positive_hour["transactions"]:,} transactions).
- The highest-volume sender account was bank {most_active_sender["bank_id"]}, account {most_active_sender["account_number"]}, with {most_active_sender["sent_transactions"]:,} sent transactions.
- The highest-volume receiver account was bank {most_active_receiver["bank_id"]}, account {most_active_receiver["account_number"]}, with {most_active_receiver["received_transactions"]:,} received transactions.
- The account with most distinct counterparties was bank {broadest_counterparty_account["bank_id"]}, account {broadest_counterparty_account["account_number"]}, with {broadest_counterparty_account["distinct_counterparties"]:,}.
- These account-level values use all observed transactions, not only history available at a prediction time. They identify candidates for temporal review, not confirmed suspicious behavior or deployable features.

## Candidate ML features

Candidates for later testing on training data only:

- Transaction-local: amount received/paid with their currencies kept separate, payment format, time-of-day/day-of-week features, and bank/account relationship indicators.
- Historical velocity: sender/receiver transaction counts, amounts per currency, and distinct counterparties computed strictly from transactions timestamped before the current transaction, using a defined lookback window and point-in-time account identity.
- Graph/flow signals: prior inbound/outbound counts, unique counterparties, and recency, calculated causally and without future edges.

Do not use `is_laundering`, patterns-file information, same-period/full-period account aggregates, or future-derived information as inference features. `transaction_id` is an identifier, not a predictive feature. Entity names/IDs and bank/account identifiers need a memorization/generalization assessment before inclusion.

## Limitations and suspicious patterns to investigate

- The dataset covers 2022-09-01 through 2022-09-18 only; no timezone is specified.
- The target is highly imbalanced. Rate estimates for small groups are unstable; category counts and positives should accompany rates.
- Currency amounts have different units and heavy ranges; no currency conversion or outlier treatment was applied.
- Exact duplicate rows and same-account transactions are retained. Their domain interpretation is unresolved.
- Account frequency and counterparty counts here use the entire observation period and labels are available for descriptive analysis; these aggregates leak future information if directly used for prediction.
- High transaction activity and high counterparty count are candidates for investigation, not proof of suspiciousness. Review entity behavior and temporally ordered histories before drawing case-level conclusions.

## Split and feature engineering recommendations

1. Primary benchmark range is 2022-09-01 to {PRIMARY_END}: train 2022-09-01–07, validation 2022-09-08, test 2022-09-09–10. Row shares by window ({split_volume_note}) are of all rows.
2. Report the 2022-09-11–18 tail ({sparse_tail_transactions:,} transactions) separately as a label-shift stress test, never pooled into the test set or used for model or threshold selection. Do not move records across time to balance class counts.
3. Keep every transaction in a related account/pattern episode on the same side of a split where practical; also report strict forward-in-time performance. The patterns file may be used only to build these evaluation groupings, never as a feature.
4. Use rolling/expanding point-in-time aggregates. For a transaction at time `t`, include only records with event time `< t`; define windows and tie handling explicitly.
5. Fit encoders, thresholds, imputers, feature selection, and any class-handling strategy on training data only. Do not select thresholds from full-period or test-period label results.
6. Evaluate precision-recall behavior and operational alert volumes alongside recall, given the low positive prevalence.

## Generated charts

{chr(10).join(f'- `figures/{figure}`' for figure in figures)}

Charts are aggregate summaries; currency amount comparisons use separate panels by currency and do not pool values.

## Execution

Analysis and figure generation completed in {execution_seconds:.2f} seconds. No model training or dataset writes were performed.
"""
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(report, encoding="utf-8")


def run_analysis() -> dict[str, Any]:
    started = time.perf_counter()
    WORK.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="FraudLens_eda_", dir=WORK))
    connection = duckdb.connect()
    try:
        connection.execute("SET threads=2")
        connection.execute("SET memory_limit='2GB'")
        connection.execute("SET preserve_insertion_order=false")
        connection.execute(
            f"SET temp_directory = {quote_sql_string(staging)}"
        )
        identity = validate_identity(connection)
        results = aggregate_eda(connection)
    finally:
        connection.close()
        shutil.rmtree(staging, ignore_errors=True)
    figures = write_figures(results)
    elapsed = time.perf_counter() - started
    write_report(results, identity, figures, elapsed)
    output = {
        "identity": identity,
        "results": results,
        "figures": figures,
        "report": str(REPORT.relative_to(ROOT)),
        "execution_seconds": round(elapsed, 2),
    }
    return output


if __name__ == "__main__":
    print(json.dumps(run_analysis(), indent=2, default=str))

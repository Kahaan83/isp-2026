"""Canonical account identity helpers for the HI-Small dataset."""

from __future__ import annotations

import re


_ASCII_DIGITS = re.compile(r"[0-9]+\Z")


def normalize_bank_id(bank_id: str) -> str:
    """Normalize digit-only bank IDs by removing leading zeroes."""
    if not isinstance(bank_id, str) or not _ASCII_DIGITS.fullmatch(bank_id):
        raise ValueError(f"Bank ID must contain only ASCII digits: {bank_id!r}")
    return bank_id.lstrip("0") or "0"


def canonical_account_key(bank_id: str, account_number: str) -> str:
    """Build an unambiguous key from normalized bank ID and original account ID."""
    if not isinstance(account_number, str):
        raise TypeError("Account number must remain a string.")
    normalized_bank_id = normalize_bank_id(bank_id)
    return (
        f"{len(normalized_bank_id)}:{normalized_bank_id}"
        f"{len(account_number)}:{account_number}"
    )


def normalized_bank_id_sql(expression: str) -> str:
    """Return DuckDB SQL equivalent to ``normalize_bank_id``."""
    return (
        f"CASE WHEN regexp_replace({expression}, '^0+', '') = '' THEN '0' "
        f"ELSE regexp_replace({expression}, '^0+', '') END"
    )


def canonical_account_key_sql(bank_id_expression: str, account_expression: str) -> str:
    """Return DuckDB SQL equivalent to ``canonical_account_key``."""
    bank = normalized_bank_id_sql(bank_id_expression)
    return (
        f"CAST(length({bank}) AS VARCHAR) || ':' || {bank} || "
        f"CAST(length({account_expression}) AS VARCHAR) || ':' || "
        f"{account_expression}"
    )

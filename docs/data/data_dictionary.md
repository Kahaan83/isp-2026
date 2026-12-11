# FraudLens Cleaned Dataset Dictionary

## Files and provenance

The cleaned, Zstandard-compressed Parquet files are generated from the immutable inputs under `data/raw/` by `ml/training/prepare_data.py`:

- `data/processed/transactions.parquet`
- `data/processed/accounts.parquet`

The transaction source has a repeated `Account` header. The pipeline reads all transaction fields as strings by physical column position, mapping the first `Account` to `sender_account_id` and the second to `receiver_account_id`.

## Transactions

There is one output row per source transaction row. No deduplication, sorting, balancing, or feature engineering is applied.

| Column | Parquet type | Meaning |
|---|---|---|
| `transaction_id` | VARCHAR | SHA-256 of the transaction source file SHA-256 and one-based source data-row position. Stable for unchanged source bytes and row order. |
| `timestamp` | TIMESTAMP | Source event timestamp, with no timezone assumed or attached. |
| `sender_bank_id` | VARCHAR | Source sender bank identifier, preserving its original text/leading zeroes. |
| `sender_account_id` | VARCHAR | Source sender account identifier. |
| `receiver_bank_id` | VARCHAR | Source recipient bank identifier, preserving its original text/leading zeroes. |
| `receiver_account_id` | VARCHAR | Source recipient account identifier (the second `Account` source column). |
| `amount_received` | DECIMAL(19,6) | Exact received amount as represented in source text. |
| `receiving_currency` | VARCHAR | Currency associated with `amount_received`. |
| `amount_paid` | DECIMAL(19,6) | Exact paid amount as represented in source text. |
| `payment_currency` | VARCHAR | Currency associated with `amount_paid`. |
| `payment_format` | VARCHAR | Source payment format. |
| `is_laundering` | INTEGER | Binary target label: 0 normal, 1 laundering. Not an inference-time feature. |

`DECIMAL(19,6)` was selected from the observed maximum of 13 integer digits and 6 fractional digits in both amount fields. Source format and casts were checked before export; no rounding or truncation was required.

## Accounts

All five source columns are retained and renamed to snake_case. Identifier columns remain strings.

| Column | Parquet type | Meaning |
|---|---|---|
| `bank_name` | VARCHAR | Source bank name. |
| `bank_id` | VARCHAR | Source bank identifier, preserving its exact source text. |
| `account_number` | VARCHAR | Source account number. |
| `entity_id` | VARCHAR | Source entity identifier; may be shared by multiple accounts. |
| `entity_name` | VARCHAR | Source entity name. |

### Canonical account identity contract

The source discrepancy is representational: transaction bank IDs can be zero-padded (for example, `020`) while the matching accounts-file bank ID is unpadded (`20`). Both identifiers are digit-only for this dataset.

The reusable helper is `ml/training/account_identity.py`:

1. `normalize_bank_id` accepts only non-empty ASCII digits, removes leading zeroes, and maps an all-zero ID to `"0"`.
2. The account number is retained exactly; it is never trimmed, case-folded, or numerically cast.
3. `canonical_account_key` joins the normalized bank ID and original account number with length prefixes, avoiding delimiter ambiguity.
4. Original `bank_id` and `account_number` values remain in the Parquet files. Normalization is for identity matching only.
5. Before resolving endpoints, callers must verify canonical key uniqueness among account records; a collision is an error and must not silently merge accounts.

The canonical pair is unique for all 518,581 account records. Endpoint validation resolved all 5,078,345 sender and 5,078,345 receiver identities; normalization introduced zero account-key collision groups. Do not change this policy for identifiers outside this dataset without a separately verified domain contract.

## Currency and label precautions

`amount_received` must be interpreted with `receiving_currency`; `amount_paid` must be interpreted with `payment_currency`. Do not add, compare, or aggregate monetary values across currencies without an independently specified conversion basis.

`is_laundering` is the supervised target only. The patterns text file contains explicit laundering-attempt sections and labelled transaction-like rows; do not use that file or label-derived information as inference features. Time- and entity-aware validation should be considered to limit leakage from repeated transactions and related accounts.

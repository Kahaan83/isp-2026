# HI-Small Data Cleaning Report

## Execution

Ran `ml/training/prepare_data.py` with the project `.venv` Python executable. DuckDB was configured for a 2 GB memory limit and two threads; temporary staging and spill data were kept on D:. Runtime for the final successful run was **324.13 seconds**.

Raw input files were not modified. The pipeline reads every transaction field as text and maps the duplicate `Account` columns by position. CSV parallel reading is disabled; DuckDB `WITH ORDINALITY` supplies a stable one-based source data-row position. Transaction IDs are SHA-256 digests derived from the transaction file's SHA-256 fingerprint and that row position, before any filtering or sorting. No rows were sorted or filtered.

## Transformations

- Renamed transaction columns to the specified snake_case schema; the duplicate source `Account` columns become sender and receiver account IDs.
- Preserved bank IDs, account IDs, account numbers, and entity IDs as strings. Source bank ID text, including leading-zero formatting, is retained.
- Converted timestamps to timezone-naive DuckDB `TIMESTAMP`; the source does not specify a timezone.
- Inspected amount text and observed up to 13 integer digits and 6 fractional digits. Used `DECIMAL(19,6)` for both amounts; all source values passed syntax and cast checks with no rounding or truncation.
- Renamed all account columns to snake_case and retained all five source fields.
- Wrote Zstandard-compressed Parquet. Exact duplicate and same-account records were retained.

## Validation results

| Check | Result |
|---|---:|
| Source transactions | 5,078,345 |
| Output transactions | 5,078,345 |
| Normal labels (`0`) | 5,073,168 |
| Laundering labels (`1`) | 5,177 |
| Invalid/null labels | 0 |
| Unique transaction IDs | 5,078,345 of 5,078,345 |
| Transaction missing/null/blank values | 0 in every column |
| Timestamp range | 2022-09-01 00:00:00 to 2022-09-18 16:18:00 |
| Source/output accounts | 518,581 / 518,581 |
| Unique composite account keys | 518,581 of 518,581 |
| Account missing/null/blank values | 0 in every column |
| Matched sender endpoints | 5,078,345 of 5,078,345 |
| Matched receiver endpoints | 5,078,345 of 5,078,345 |
| Unmatched sender / receiver endpoints | 0 / 0 |
| Exact duplicate extra rows / duplicate groups | 9 / 9 |

Bank identifiers are strings in both outputs. Referential checks compare their numeric values alongside the exact account number, accommodating leading-zero formatting differences without altering stored identifiers. Both source and staged-output key/link checks passed before publication.

For reusable canonical matching and collision validation, see `ml/training/account_identity.py` and the canonical identity contract in `data_dictionary.md`.

## Output files

| File | Rows | Size |
|---|---:|---:|
| `data/processed/transactions.parquet` | 5,078,345 | 276,975,676 bytes |
| `data/processed/accounts.parquet` | 518,581 | 8,466,911 bytes |

## Limitations and leakage precautions

- No timezone was inferred. The source timestamps have minute precision; timestamps are stored without timezone metadata.
- Nine exact duplicate transaction rows remain. They were retained because the task requires preserving all source transactions; their domain meaning remains for architect review.
- Amount summaries are in their source currencies; no currency conversion was performed. Same-account transfers were also retained.
- `is_laundering` is a target label, not an inference feature. The patterns file exposes laundering attempt markers and must not contribute inference-time features.
- Consider time-based and entity/account-aware validation to reduce leakage from repeated transactions and connected accounts.

## Errors and unresolved issues

An initial preflight attempt compared bank ID strings literally and consequently reported all endpoints unmatched; it stopped before producing outputs. Inspection showed different leading-zero formatting between transaction and account source IDs. The final pipeline validates referential integrity using numeric comparison for bank IDs plus exact account-number matching, while preserving all source ID strings. The final run passed all required checks; no unresolved validation failures remain.

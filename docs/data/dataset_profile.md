# HI-Small Dataset Profile

## Scope and method

Profiled the three files under `data/raw/` without changing them. DuckDB ran with a 2 GB memory limit, two threads, and a temporary spill directory on D:. CSV structure and aggregates were read with DuckDB; only the CSV header and a short excerpt of the patterns text were read directly. No full transaction dataset was loaded into Pandas.

The pattern-file inspection was limited to its first 25 lines. Amount statistics below were computed separately for received and paid amounts from the cleaned Parquet output, grouped by the corresponding currency, using DuckDB approximate medians.

## Transaction file

File: `HI-Small_Trans.csv`

The raw header has 11 fields. The name `Account` occurs twice; DuckDB resolves the second occurrence to `Account_1` when reading the CSV.

Raw header, in order: `Timestamp`, `From Bank`, `Account`, `To Bank`, `Account`, `Amount Received`, `Receiving Currency`, `Amount Paid`, `Payment Currency`, `Payment Format`, `Is Laundering`.

| Raw header / DuckDB name | Inferred type |
|---|---|
| Timestamp | TIMESTAMP |
| From Bank | VARCHAR |
| Account | VARCHAR |
| To Bank | VARCHAR |
| Account (DuckDB: `Account_1`) | VARCHAR |
| Amount Received | DOUBLE |
| Receiving Currency | VARCHAR |
| Amount Paid | DOUBLE |
| Payment Currency | VARCHAR |
| Payment Format | VARCHAR |
| Is Laundering | BIGINT |

First five records, abbreviated to the available data fields, were read from DuckDB:

| Timestamp | From Bank | Account | To Bank | Recipient account | Amount Received | Receiving Currency | Amount Paid | Payment Currency | Payment Format | Is Laundering |
|---|---|---|---|---|---:|---|---:|---|---|---:|
| 2022-09-01 00:20:00 | 010 | 8000EBD30 | 010 | 8000EBD30 | 3697.34 | US Dollar | 3697.34 | US Dollar | Reinvestment | 0 |
| 2022-09-01 00:20:00 | 03208 | 8000F4580 | 001 | 8000F5340 | 0.01 | US Dollar | 0.01 | US Dollar | Cheque | 0 |
| 2022-09-01 00:00:00 | 03209 | 8000F4670 | 03209 | 8000F4670 | 14675.57 | US Dollar | 14675.57 | US Dollar | Reinvestment | 0 |
| 2022-09-01 00:02:00 | 012 | 8000F5030 | 012 | 8000F5030 | 2806.97 | US Dollar | 2806.97 | US Dollar | Reinvestment | 0 |
| 2022-09-01 00:06:00 | 010 | 8000F5200 | 010 | 8000F5200 | 36682.97 | US Dollar | 36682.97 | US Dollar | Reinvestment | 0 |

| Finding | Result |
|---|---:|
| Total transactions | 5,078,345 |
| Normal (`Is Laundering = 0`) | 5,073,168 |
| Laundering (`Is Laundering = 1`) | 5,177 |
| Laundering share | 0.1019% |
| Other or null labels | 0 |
| Missing/null/blank values | 0 in every column |
| Timestamp range | 2022-09-01 00:00:00 to 2022-09-18 16:18:00 |
| Exact duplicate extra rows | 9, across 9 duplicated row groups |
| Rows with same sender and recipient bank and account | 591,212 |
| Non-positive received or paid amounts | 0 |
| Same-currency rows where received and paid amounts differ by more than 0.01 | 0 |

Payment formats: ACH, Bitcoin, Cash, Cheque, Credit Card, Reinvestment, Wire.

Both currency fields had the same 15 observed values: Australian Dollar, Bitcoin, Brazil Real, Canadian Dollar, Euro, Mexican Peso, Ruble, Rupee, Saudi Riyal, Shekel, Swiss Franc, UK Pound, US Dollar, Yen, Yuan.

Source amount strings contain at most 13 integer digits and 6 fractional digits, supporting exact `DECIMAL(19,6)` storage without rounding. Amounts are reported in their source currencies and must not be added across currencies.

Received amounts (`Amount Received`, grouped by `Receiving Currency`):

| Currency | Rows | Min | Approx. median | Mean | Max |
|---|---:|---:|---:|---:|---:|
| Australian Dollar | 138,511 | 0.010000 | 1,315.623109 | 341,669.795342 | 2,474,350,163.850000 |
| Bitcoin | 148,151 | 0.000001 | 0.066255 | 20.516458 | 135,890.107125 |
| Brazil Real | 71,544 | 0.010000 | 5,470.653000 | 4,707,877.801806 | 149,963,208,139.350000 |
| Canadian Dollar | 141,357 | 0.010000 | 1,133.342786 | 591,931.549763 | 21,500,692,156.370000 |
| Euro | 1,172,017 | 0.010000 | 736.452035 | 258,098.457955 | 13,463,989,346.240000 |
| Mexican Peso | 111,030 | 0.010000 | 19,750.570206 | 6,903,538.461241 | 30,893,133,697.470000 |
| Ruble | 157,361 | 0.010000 | 74,774.412840 | 67,294,299.791155 | 626,035,501,453.450000 |
| Rupee | 192,065 | 0.010000 | 69,363.469241 | 48,317,117.587629 | 965,933,305,301.710000 |
| Saudi Riyal | 89,971 | 0.010000 | 3,514.599250 | 711,809.725406 | 3,725,982,237.050000 |
| Shekel | 194,988 | 0.010000 | 3,163.731093 | 1,063,976.746240 | 9,494,645,650.850000 |
| Swiss Franc | 237,884 | 0.010000 | 787.924031 | 321,284.836677 | 3,576,832,569.120000 |
| UK Pound | 181,255 | 0.010000 | 679.669391 | 252,363.720887 | 1,397,660,064.970000 |
| US Dollar | 1,879,341 | 0.010000 | 882.521105 | 313,640.219919 | 16,620,608,535.740000 |
| Yen | 156,319 | 0.010000 | 104,266.377218 | 49,052,979.386334 | 1,046,302,363,293.480000 |
| Yuan | 206,551 | 0.010000 | 6,733.143557 | 1,720,875.471093 | 5,243,597,783.030000 |

Paid amounts (`Amount Paid`, grouped by `Payment Currency`):

| Currency | Rows | Min | Approx. median | Mean | Max |
|---|---:|---:|---:|---:|---:|
| Australian Dollar | 136,769 | 0.010000 | 1,306.652925 | 342,938.772729 | 2,474,350,163.850000 |
| Bitcoin | 146,066 | 0.000001 | 0.070335 | 20.809274 | 135,890.107125 |
| Brazil Real | 70,703 | 0.010000 | 5,335.270497 | 4,383,740.470597 | 149,963,208,139.350000 |
| Canadian Dollar | 140,042 | 0.010000 | 1,140.218168 | 578,109.867760 | 21,500,692,156.370000 |
| Euro | 1,168,297 | 0.010000 | 750.660293 | 263,134.474031 | 13,463,989,346.240000 |
| Mexican Peso | 110,159 | 0.010000 | 18,980.752003 | 5,959,023.611083 | 30,893,133,697.470000 |
| Ruble | 155,178 | 0.010000 | 69,929.222662 | 43,185,445.667035 | 626,035,501,453.450000 |
| Rupee | 190,202 | 0.010000 | 65,931.850860 | 36,845,202.578518 | 965,933,305,301.710000 |
| Saudi Riyal | 89,014 | 0.010000 | 3,520.190349 | 715,956.332159 | 3,725,982,237.050000 |
| Shekel | 192,184 | 0.010000 | 3,104.164725 | 985,408.894493 | 9,494,645,650.850000 |
| Swiss Franc | 234,860 | 0.010000 | 795.612817 | 322,642.259646 | 3,576,832,569.120000 |
| UK Pound | 180,738 | 0.010000 | 694.327838 | 253,878.627474 | 1,397,660,064.970000 |
| US Dollar | 1,895,172 | 0.010000 | 913.886742 | 367,153.780541 | 16,620,608,535.740000 |
| Yen | 155,209 | 0.010000 | 96,836.061466 | 41,019,282.575958 | 1,046,302,363,293.480000 |
| Yuan | 213,752 | 0.010000 | 6,098.152152 | 1,643,783.104370 | 5,243,597,783.030000 |

## Accounts file

File: `HI-Small_accounts.csv`

| Column | Inferred type |
|---|---|
| Bank Name | VARCHAR |
| Bank ID | BIGINT |
| Account Number | VARCHAR |
| Entity ID | VARCHAR |
| Entity Name | VARCHAR |

The first five rows were read. They contain bank name and ID, account number, entity ID, and entity name. No values were null or blank in these five fields.

| Bank Name | Bank ID | Account Number | Entity ID | Entity Name |
|---|---:|---|---|---|
| Portugal Bank #4507 | 331579 | 80B779D80 | 80062E240 | Sole Proprietorship #50438 |
| Canada Bank #27 | 210 | 809D86900 | 800C998A0 | Corporation #33520 |
| UK Bank #33 | 21884 | 80812BE00 | 800C47F50 | Partnership #35397 |
| Germany Bank #4815 | 32742 | 81047F300 | 80096F0B0 | Corporation #48813 |
| National Bank of Harrisburg | 127390 | 80BD8CF00 | 800FB8760 | Corporation #889 |

| Finding | Result |
|---|---:|
| Account records | 518,581 |
| Distinct bank IDs | 30,470 |
| Distinct account numbers | 518,573 |
| Distinct `(Bank ID, Account Number)` pairs | 518,581 |
| Duplicate composite-key rows | 0 |
| Distinct entity IDs | 166,207 |
| Missing/null/blank values | 0 in every column |

Missing values by account column: Bank Name 0; Bank ID 0; Account Number 0; Entity ID 0; Entity Name 0.

`(Bank ID, Account Number)` is unique in the source; Account Number alone is not unique. Entity IDs are shared across multiple account records, so they are not account identifiers. The IDs are stored as strings in cleaned outputs. Referential checks compare bank IDs numerically while preserving their source string forms because the transaction and account files can encode the same bank ID with different leading-zero padding.

## Patterns file

File: `HI-Small_Patterns.txt`. Only the first 25 lines were inspected. The file is a text representation of laundering-attempt patterns: section markers such as `BEGIN LAUNDERING ATTEMPT - FAN-OUT: Max 16-degree Fan-Out` and `END LAUNDERING ATTEMPT` surround comma-separated transaction-like records. The visible fields align positionally with transaction timestamp, sender bank/account, recipient bank/account, received amount/currency, paid amount/currency, payment format, and label. Pattern timestamps use `YYYY/MM/DD HH:MM` precision, unlike the transaction CSV's timestamp format.

The excerpt also begins a `CYCLE` attempt section (`Max 10 hops`). All 16 transaction rows in the first visible `FAN-OUT` section were matched against the transaction CSV at minute-level timestamp precision and on the transaction fields; all 16 matched rows had `Is Laundering = 1`. This confirms the relationship for that sample only. The remainder of the patterns file was not inspected, so its full section inventory and coverage are unknown.

## Relationships between files

- Transaction sender and recipient endpoints use bank/account pairs corresponding to `Bank ID` and `Account Number` in the accounts file. Bank IDs are preserved as strings in outputs; relationship validation compares their numeric values to accommodate differing leading-zero padding.
- All 5,078,345 sender endpoints and all 5,078,345 recipient endpoints matched an account record using `(Bank ID, Account Number)`.
- The accounts file supplies entity IDs/names and bank metadata for those endpoints. Entity IDs can associate multiple account records.
- The patterns file contains transaction-like records and explicit laundering-attempt group markers. The sample matched labelled transactions, so it is label/provenance information, not an independent inference-time feature source.

## Data quality concerns and limitations

1. The duplicate `Account` CSV header causes parser-specific renaming (`Account_1`). Assign an explicit recipient-account name in the cleaned schema and preserve the original-to-cleaned mapping.
2. Nine exact duplicate transaction rows were found. Determine whether these are repeated source records or legitimate repeated events before deduplication; retain raw data and document any rule.
3. Account Number is not globally unique; use the composite bank/account key. Preserve transaction bank codes as strings in source-oriented data so leading-zero representations are not lost.
4. The 591,212 same-bank, same-account endpoint rows merit investigation, but they are not established errors.
5. No missing values were detected under DuckDB's CSV parsing and blank-string checks. This does not rule out invalid domain values or parser-specific issues.
6. Amount distributions are summarized above, but no outlier thresholds or currency conversion consistency checks were applied. The full patterns file was not examined.
7. The observed transaction period is under three weeks. No timezone information was inferred from the timestamp column.

## Leakage risks

- `Is Laundering` is the target and must never be used as an inference feature.
- `HI-Small_Patterns.txt` contains explicit laundering-attempt markers and labelled transaction sequences. Do not use it to create inference-time features or allow it to cross train/test boundaries.
- Random row splits can leak repeated transactions, shared accounts/entities, and related pattern sequences. Prefer time-aware evaluation and group related cases/entities when the task design permits.
- Entity names/IDs and bank identifiers may enable memorization. Assess their intended availability and generalization before including them as model features.

## Recommendations for the next cleaning phase

1. Keep raw files immutable; the cleaned schema now provides unambiguous sender/receiver field names and a documented bank/account key.
2. Investigate the nine duplicate rows and same-account endpoints before applying any exclusions.
3. Use the amount summaries as descriptive baselines; investigate outliers and currency conversion behavior without combining currencies.
4. Preserve the timezone-unspecified timestamps and validate currency/payment-format domains before further transformation.
5. Keep label/pattern-derived fields out of inference features; design time- and entity-aware validation before feature engineering.

## Profiling issue resolution

The earlier currency-summary query's binder error was avoided by selecting the amount and currency columns explicitly for each side. Received statistics use `Amount Received` grouped by `Receiving Currency`; paid statistics use `Amount Paid` grouped by `Payment Currency`. Both use DuckDB `approx_quantile(..., 0.5)` for the median. The account composite key was also verified unique (518,581 distinct keys for 518,581 rows).

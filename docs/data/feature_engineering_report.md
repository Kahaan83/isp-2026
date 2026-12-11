# Phase 008: Feature Engineering and Chronological Splitting Report

## Outputs

| File | Purpose |
|---|---|
| `ml/training/build_features.py` | Pipeline, validation, independent audit, manifest writer (CLI: `--pilot N`, `--full`) |
| `ml/tests/test_features.py` | 24 synthetic-fixture `unittest` tests |
| `ml/notebooks/03_feature_engineering.ipynb` | Read-only inspection of the published outputs |
| `docs/data/feature_dictionary.md` | Exact formulas, windows, null policy, eligibility, online requirements |
| `docs/data/split_manifest.json` | Frozen split intervals, counts, positives, prevalence |
| `data/processed/features.parquet` | 5,078,345 rows x 30 columns (4 metadata/target + 12 local + 14 historical), 365.7 MiB, ZSTD |

`transactions.parquet` and `accounts.parquet` were not modified. Identity comes from the shared `account_identity.py` helper applied to the transaction endpoints (the approved EDA already showed 100% resolution against `accounts.parquet`, so the accounts file was not re-read).

## Method

* Each transaction yields two label-free events (outgoing for the sender, incoming for the receiver) keyed by the canonical account key (mapped to dense integer IDs internally; IDs are not output).
* DuckDB `RANGE` window frames ending at `1 MICROSECOND PRECEDING` give `[t-W, t)`. `RANGE` treats equal timestamps as peers, so same-timestamp events are excluded without ordering them.
* Counts use one window pass per account partition (`FILTER` on direction), distinct counterparties use windowed `COUNT(DISTINCT)`, elapsed time uses an unbounded-preceding `MAX(timestamp)`, and currency-specific means partition by account, direction and currency. No self-joins, no Python per-row loops, no Pandas.
* Processing runs in 8 account-hash buckets (events are partitioned by account, so results are bucket-independent; a test confirms 1 vs 5 buckets agree). Staging lives in a DuckDB file on D:; spill on D:; DuckDB capped at 2 GB / 2 threads.
* The final file is written to a staged location, validated, and only then copied to `data/processed/features.parquet` (atomic rename).

## Chronological split (frozen, half-open)

The full-period EDA informed these boundaries (the dense Sep 1-10 period versus the sparse, label-shifted Sep 11-18 tail). They were set before any model exists and are not tunable on test or stress data.

| Split | Interval | Transactions | Positives | Prevalence |
|---|---|---:|---:|---:|
| train | [2022-09-01, 2022-09-08) | 3,731,672 | 3,027 | 0.0811% |
| validation | [2022-09-08, 2022-09-09) | 482,773 | 539 | 0.1116% |
| primary_test | [2022-09-09, 2022-09-11) | 862,792 | 956 | 0.1108% |
| tail_stress | [2022-09-11, 2022-09-19) | 1,108 | 655 | 59.1155% |
| **total** | | **5,078,345** | **5,177** | 0.1019% |

Rules: `tail_stress` is never pooled with `primary_test`; neither is used for model selection, feature selection or threshold tuning. History may include earlier transactions from previous splits, never their labels. The tail is all ACH and only 1,108 rows, so it is a label-shift stress test, not a benchmark. The first tail row is 2022-09-11 00:05.

## Implemented features

All 12 transaction-local and 14 historical features requested; see `feature_dictionary.md`. **Deferred: none.** Exact rolling distinct counts were affordable.

Null rates (published file): `sender_secs_since_prev_out` 9.9% (502,628), `receiver_secs_since_prev_in` 8.4% (424,955), `sender_mean_paid_24h_same_ccy` 19.8% (1,006,535), `receiver_mean_received_24h_same_ccy` 22.3% (1,135,000). All count features have zero nulls. By split, the elapsed-time null rate is 13.4% (sender) / 11.4% (receiver) in train versus about 0.2% / 0.05% in validation and primary_test, the visible effect of dataset-start truncation (see limitations).

## Validation

Published-file checks (all passed, run before publication on the staged file): 5,078,345 rows and 5,177 positives preserved; transaction IDs unique; every row in exactly one split and inside its interval; intervals disjoint; no inf/NaN; counts non-null and non-negative; elapsed seconds strictly positive; no row multiplication (row counts checked after the identity join, after the history stages and in the output); no history on the first timestamp group. Logical identities between features hold with zero violations (1h <= 24h; distinct <= count and zero exactly when count is zero; `secs_since_prev <= 86400` exactly when the 24h count is positive; means non-null only when the 24h count is positive; means positive).

**Independent audit on the real data:** 60 random accounts (20-3,000 events each; 2,435 transactions) were recomputed with a slow, bisect-based reference implementation that shares no code with the SQL; 17,577 feature values compared, 0 mismatches. Very high-volume accounts (for example the 168,672-send account) are outside the audited sample (reference cost) and are covered by the SQL identities and the synthetic tests only.

## Synthetic test results

`.venv\Scripts\python.exe -m unittest discover -s ml/tests -v`: **24 tests, all passing** (~87 s). Coverage:

* Hand-computed expectations: identical timestamps (including duplicate-content rows with distinct IDs), self-transfers (counted as both outgoing and incoming), multiple currencies (means never mix; cross-currency flag), cold-start accounts, window boundaries (1h and 24h lower bound inclusive; the event 1 minute outside excluded; elapsed 86,400 s), bank-ID normalisation (`020` == `20`, while `("2","0A1")` is a different account), all split boundaries, history crossing split boundaries.
* Randomised fixture (360 rows, heavy timestamp ties, padded bank IDs, three currency pairs) against the brute-force reference for every historical value (>4,000 comparisons) plus local features.
* Guards: row outside the frozen splits, duplicate transaction ID, non-digit bank ID are rejected; a wrong expected count blocks publication; the pilot interval always ends on a complete timestamp group; bucket-count invariance.
* One hand expectation in the first run was wrong (I omitted one incoming transaction for the receiver); the implementation and the reference agreed, and the expectation was corrected.

## Leakage test results

| Test | Result |
|---|---|
| Rewrite every event after a cutoff (accounts, amounts, currencies, timestamps) | Features of all earlier rows (>50) unchanged |
| Add 60 extra events at exactly the scored timestamp | Features of all rows at or before that timestamp unchanged; later rows do change (so the events are used causally) |
| Flip every `is_laundering` label | All 26 predictors identical; only the target differs |
| Schema check | No raw bank/account/entity identifiers in the output |

## Pilot and full runtime

| Run | Rows | Total | History windows | Peak process memory |
|---|---:|---:|---:|---:|
| Pilot (Sep 1 00:00-00:04, complete groups) | 54,740 | 19.5 s | 8.4 s | not captured (counter bug, fixed) |
| Scaling probe (Sep 1 to 05:39) | 500,277 | 92.6 s | 35.9 s | 395 MB |
| **Full** | **5,078,345** | **1,039.3 s (17.3 min)** | 431.9 s | **1,949 MB** |

Full-run stage times: source load 103.5 s, account IDs 293.5 s, event stream 19.6 s, history windows 431.9 s, assemble/write 128.9 s, validation plus audit 56.9 s. The pilot alone suggested up to about 30 minutes under naive linear extrapolation, so the 500k probe was added to confirm scaling before committing to the full run; the full run came in under the 30-minute limit and was run once. Resources: staging database about 960 MB on D:, final file 365.7 MiB on C: (about 32 GB free). Peak resident memory of 1.95 GB sits close to the DuckDB 2 GB cap on an 8 GB machine; spill went to D:.

## Errors and limitations

* **Same-timestamp exclusion with minute-resolution timestamps:** only 15,018 distinct timestamps exist, about 338 transactions per minute on average, so bursts inside a minute are invisible to each other's features. This is the required leakage-safe semantics but weakens short-window signals; the online service must apply the identical rule.
* **Dataset-start truncation:** history begins 2022-09-01 00:00 (rows at that minute have none by construction; the first 24 hours under-count). This is why train null rates for elapsed-time features are about 13% versus about 0.2% later. The service needs back-filled history, otherwise training and serving history lengths differ.
* **Hour-0 and `day_of_week` caution:** hour 0 is a batch-like concentration tied to payment format (mostly Reinvestment); `hour_of_day` partly duplicates `payment_format`, and `day_of_week` has only 2-3 instances per weekday. Both are included but flagged "evaluate with and without".
* **Bitcoin format vs currency:** 146,013 rows are Bitcoin in format and both currencies; 78 / 2,138 / 53 differ partially. Format and currency are kept as separate, non-interchangeable features.
* **tail_stress is tiny and all ACH (1,108 rows, 59% positive):** only a label-shift diagnostic.
* **Amounts as DOUBLE:** values above about 9e15 lose sub-unit precision; no clipping or conversion applied (currencies never combined).
* **Pilot representativeness:** the first minutes of Sep 1 are dominated by midnight batch activity; the scaling probe, not the 50k pilot, drove the decision to run in full.
* **Audit coverage:** the independent audit samples moderate-activity accounts; extreme accounts rely on SQL identities and unit tests.
* **Leftovers on D:** `D:\FraudLens_features_work` (pilot output and notebook spill folder, a few MB) and `D:\FraudLens_full_run.log` remain; my cleanup command was blocked by a safety check, so deleting them is left to you. The staging database for the full run was removed automatically.
* No models, encoders, scalers, SMOTE or undersampling were used; nothing was installed; no Git repository was initialised.

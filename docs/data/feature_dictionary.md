# FraudLens Feature Dictionary (Phase 008)

Source of truth: `ml/training/build_features.py`. Output: `data/processed/features.parquet`
(one row per transaction; 30 columns). The future FastAPI inference service must reproduce
these semantics exactly.

## Conventions that apply to every feature

| Topic | Rule |
|---|---|
| Account identity | Canonical key from `ml/training/account_identity.py`: bank ID with leading zeroes removed (`"020"` -> `"20"`, `"000"` -> `"0"`) combined with the **unchanged** account number in a length-prefixed key. `("2","0A1")` and `("20","A1")` are different accounts. Keys are never output. |
| Historical window | `[t - W, t)`: events with `t - W <= event_time < t`. The lower bound is inclusive and the upper bound is exclusive. |
| Same-timestamp events | **Excluded.** Every event whose timestamp equals the scored transaction's timestamp is invisible to it, including its own duplicates, self-transfer twin events and other transactions in the same minute. No order is invented between identical timestamps. Source timestamps have minute resolution, so a burst inside one minute is invisible to features of that minute. |
| Events that count | Every earlier transaction counts as history regardless of split. **Labels are never read** by any history feature. |
| Direction | An *outgoing* event of account X is a transaction X sent; an *incoming* event is one X received. A self-transfer is both one outgoing and one incoming event of the same account. |
| Dataset-start truncation | History starts at the first observed transaction (2022-09-01 00:00:00). Accounts active before that appear cold-started and early-period history is truncated: the first 24 hours systematically under-count 24h features, and 2022-09-01 00:00 rows have zero history by construction. A deployed service has different real history; it must be back-filled from its own data store before scoring (see "Online inference"). |
| Currencies | Amounts in different currencies are never summed, averaged or compared. Currency-specific means only use events in the same currency as the scored transaction. |
| Payment format vs. currency | They are separate attributes and are not interchangeable. Of 146,091 Bitcoin-*format* transactions only 146,013 are Bitcoin in both currency fields; 78 are Bitcoin-format with no Bitcoin currency, 2,138 are received in Bitcoin without the format, and 53 are paid in Bitcoin without the format. |
| Hour-0 / payment-format dependency | Hour 0 holds 634,726 transactions (3.3x any other hour); the excess is concentrated in Reinvestment (235,962) and Credit Card (200,179), and only 18,034 rows are stamped exactly 00:00:00. `hour_of_day` therefore partly duplicates `payment_format`; see its eligibility note. |
| Numeric types | Amounts are cast from DECIMAL(19,6) to DOUBLE. Values above ~9e15 (a few extreme outliers) lose sub-unit precision; they are not rounded or clipped. |
| Unit of time | Elapsed times are seconds. Timestamps carry no timezone; hour and weekday are the source wall-clock values. |
| Fitting | No encoder, scaler, imputer or threshold has been fitted. Categorical columns are raw strings. |

## Metadata and target (never predictors)

| Column | Type | Formula | Notes |
|---|---|---|---|
| `transaction_id` | VARCHAR | source value, unique | Identifier only. |
| `timestamp` | TIMESTAMP | source `timestamp` | Used for ordering and splitting only. |
| `split` | VARCHAR | `train` `[2022-09-01, 2022-09-08)`, `validation` `[09-08, 09-09)`, `primary_test` `[09-09, 09-11)`, `tail_stress` `[09-11, 09-19)` | Frozen half-open intervals. `tail_stress` is never pooled with `primary_test`. |
| `is_laundering` | INTEGER (0/1) | source label | Target. Excluded from every predictor computation. |

Raw bank, account, entity and transaction identifiers are **not** in the output and must not be added as predictors.

## Transaction-local features

All are pure functions of the single scored transaction. Window: none. Null policy: never null
(source columns are non-null; validated). Online requirement: available in the request payload.

| Feature | Type | Exact formula | Model eligibility | Online inference requirements |
|---|---|---|---|---|
| `amount_paid` | DOUBLE | `CAST(amount_paid AS DOUBLE)`, in `payment_currency` units | Eligible. Heavy-tailed and currency-denominated: only interpretable together with `payment_currency`; never pool across currencies. | Request amount and currency. |
| `amount_received` | DOUBLE | `CAST(amount_received AS DOUBLE)`, in `receiving_currency` units | Same as above. | Request amount and currency. |
| `log1p_amount_paid` | DOUBLE | `ln(1.0 + amount_paid)` | Eligible (preferred over raw for linear/NN models). Amounts are > 0 (min 1e-6). | Compute from the request. |
| `log1p_amount_received` | DOUBLE | `ln(1.0 + amount_received)` | Eligible. | Compute from the request. |
| `payment_currency` | VARCHAR | source value | Eligible after an encoder is fitted on **train only**; unseen categories need a policy. | Request field. |
| `receiving_currency` | VARCHAR | source value | Same. | Request field. |
| `payment_format` | VARCHAR | source value | Eligible after train-only encoding. Dominant signal in EDA (ACH 86.6% of positives); date-range label shift applies (the sparse tail is all ACH). | Request field. |
| `hour_of_day` | TINYINT 0-23 | `extract(hour FROM timestamp)` | **Eligible with caution**: partly redundant with `payment_format` (hour-0 batch concentration). Evaluate with and without. | Hour of the request timestamp (same timezone convention as the data). |
| `day_of_week` | TINYINT 0-6 | `isodow(timestamp) - 1` (Monday = 0 ... Sunday = 6) | **Eligible with caution**: the data span only 18 days (2-3 instances per weekday) so it can encode calendar position rather than behaviour. Evaluate with and without. | Weekday of the request timestamp. |
| `is_same_bank` | BOOLEAN | `normalize_bank_id(sender_bank_id) = normalize_bank_id(receiver_bank_id)` | Eligible. | Both bank IDs; apply the same normalisation. |
| `is_same_account` | BOOLEAN | `canonical_account_key(sender) = canonical_account_key(receiver)` | Eligible. Same-account rows have a 0.0019% positive rate in EDA. | Both bank + account IDs; use the shared helper. |
| `is_cross_currency` | BOOLEAN | `payment_currency <> receiving_currency` | Eligible. | Both currencies. |

## Historical behavioural features

All use the canonical account key and the window `[t - W, t)` with same-timestamp exclusion.
Count features are never null (0 when no history). Online requirement common to all: a per-account
event store holding the account's events (time, direction, counterparty key, currency, amount) for at
least the previous 24 hours, queried **before** the scored transaction is appended, and filtered by
timestamp (`event_time < t`), not by arrival order. Model eligibility for all: **eligible** (computed
causally; no labels). Because history includes events from earlier splits, validation/test rows can
see train-period events (without labels) exactly as production would.

| Feature | Type | Exact formula | Window | Null policy |
|---|---|---|---|---|
| `sender_out_count_1h` | INTEGER | number of outgoing events of the **sender** | `[t-1h, t)` | 0 if none |
| `sender_out_count_24h` | INTEGER | same | `[t-24h, t)` | 0 if none |
| `sender_in_count_1h` | INTEGER | number of **incoming** events of the sender | `[t-1h, t)` | 0 if none |
| `sender_in_count_24h` | INTEGER | same | `[t-24h, t)` | 0 if none |
| `receiver_in_count_1h` | INTEGER | number of incoming events of the **receiver** | `[t-1h, t)` | 0 if none |
| `receiver_in_count_24h` | INTEGER | same | `[t-24h, t)` | 0 if none |
| `receiver_out_count_1h` | INTEGER | number of outgoing events of the receiver | `[t-1h, t)` | 0 if none |
| `receiver_out_count_24h` | INTEGER | same | `[t-24h, t)` | 0 if none |
| `sender_distinct_receivers_24h` | INTEGER | `COUNT(DISTINCT counterparty key)` over the sender's outgoing events (counterparty = receiver; a self-transfer counts the account itself) | `[t-24h, t)` | 0 if none |
| `receiver_distinct_senders_24h` | INTEGER | `COUNT(DISTINCT counterparty key)` over the receiver's incoming events (counterparty = sender) | `[t-24h, t)` | 0 if none |
| `sender_secs_since_prev_out` | DOUBLE | `t - max(event_time)` over the sender's outgoing events with `event_time < t` (seconds, strictly positive) | **unbounded** past (back to dataset start) | **NULL** if the sender has no earlier outgoing event |
| `receiver_secs_since_prev_in` | DOUBLE | `t - max(event_time)` over the receiver's incoming events with `event_time < t` | unbounded past | **NULL** if none |
| `sender_mean_paid_24h_same_ccy` | DOUBLE | `AVG(amount_paid)` over the sender's outgoing events whose `payment_currency` equals the scored `payment_currency` | `[t-24h, t)` | **NULL** if no such event (even when other-currency history exists) |
| `receiver_mean_received_24h_same_ccy` | DOUBLE | `AVG(amount_received)` over the receiver's incoming events whose `receiving_currency` equals the scored `receiving_currency` | `[t-24h, t)` | **NULL** if no such event |

Logical identities enforced by validation: `1h count <= 24h count`; distinct count <= event count
(and `= 0` exactly when the count is 0); `secs_since_prev <= 86400` exactly when the 24h count is
positive; a mean is non-null only when the 24h count is positive.

Notes:

- Exact rolling distinct counts were affordable (DuckDB windowed `COUNT(DISTINCT)`), so neither
  distinct feature is deferred.
- `sender_secs_since_prev_out` / `receiver_secs_since_prev_in` have an unbounded look-back, so the
  online store must keep the last event time per account and direction for the entire history, not
  just 24 hours.
- Models need an explicit policy for NULL (for example indicator + sentinel) decided on training data
  only; that is intentionally not applied here.

## Online inference checklist (FastAPI service)

1. Normalise bank IDs and build the canonical key with `account_identity.py` (same code, not a re-implementation).
2. For each of the sender and receiver, read history from the store **before** inserting the scored transaction.
3. Apply `event_time >= t - W AND event_time < t`; equal timestamps never count, even if they arrived earlier.
4. Compute counts (0 when empty), distinct counts, strictly positive elapsed seconds (NULL when no earlier event) and same-currency means (NULL when empty).
5. Insert the transaction's two events (outgoing for the sender, incoming for the receiver) after scoring.
6. Back-fill the store from historical data at deployment; otherwise training/serving history lengths differ (dataset-start truncation).
7. Never feed labels, pattern information, full-period aggregates or raw identifiers to the model.

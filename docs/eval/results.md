# Evaluation results

Numbers recorded by the task that produced them. Evaluation-only data (the patterns file) is used
here and in `fraudlens/eval/` only, never in features, rules, models or tools.

## Patterns matcher (Task 1.1), real HI-Small data, 12 Dec 2026

Command: `match_patterns(data/raw/HI-Small_Patterns.txt, data/processed/transactions.parquet, ...)`
(7.1 s on the i3-8130U laptop).

| Count | Value |
|---|---:|
| Attempts parsed | 370 |
| Pattern rows | 3,209 |
| Matched (exactly one candidate) | 3,209 |
| Ambiguous | 0 |
| Unmatched | 0 |

Per typology (rows, all matched): BIPARTITE 263, CYCLE 287, FAN-IN 318, FAN-OUT 342,
GATHER-SCATTER 716, RANDOM 191, SCATTER-GATHER 626, STACK 466.

Cross-checks (the code never reads labels; this check is done in analysis only):
- All 3,209 matched transactions have `is_laundering = 1`, and the 3,209 ids are distinct.
- The patterns file covers 3,209 of the 5,177 positives (62%). The other 1,968 positives belong to no listed
  attempt, so typology evaluation can only be reported on the listed share.
- Matched rows by split: train 1,641, validation 328, primary_test 585, tail_stress 655.
- The real file's headers carry suffixes (`FAN-OUT:  Max 16-degree Fan-Out`) and its bank ids are
  zero-padded (`021174`). Both are handled and covered by tests.

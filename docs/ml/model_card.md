# FraudLens model card

Owner: Hitaksh. Phases that change the model add a section here; the newest model is listed first once Phase 010 lands.

## Rules layer (Task 1.2)

Three transparent rules, fitted on the train split without labels (`fraudlens/detection/rules.py`;
parameters in `docs/ml/rule_params.json` and seeded into the `rules` table). Each looks only at
events strictly before the scored transaction. The fit aims for at most 0.2% of train rows per
rule (`fit_rule_params`).

| Rule | Definition | Fitted parameters |
|---|---|---|
| R1 structuring | the amount is in the 10% band just below a per-currency threshold, and the sender made at least 3 earlier sends in that currency within 24h, all in the same band | per-currency thresholds (USD 250, Euro 250, Yen 250,000, Rupee 100,000, Ruble 100,000, Mexican Peso 20,000, Canadian/Australian Dollar 2,500, Yuan, Shekel, Saudi Riyal 2,000, Brazil Real, Swiss Franc, UK Pound 1,000, Bitcoin 500; default 10,000) |
| R2 velocity | `sender_out_count_1h` is at least `k1` and at least `ratio` times the sender's 24h hourly average | `k1` = 662, `ratio` = 3 |
| R3 round trip | the receiver sent the sender, within 24h, an amount within `tolerance` in the same currency (self-transfers never fire) | `tolerance` = 5%, window 24h |

Fire counts and overlap with laundering (positives are read only to produce this table):

| Rule | Train fires (rate) | Validation fires / positives | primary_test fires / positives |
|---|---|---|---|
| R1 | 6,179 (0.166%), 10 positives | 1,080 / 4 | 1,591 / 2 |
| R2 | 7,422 (0.199%), 12 positives | 0 / 0 | 0 / 0 |
| R3 | 35 (0.001%), 10 positives | 5 / 2 | 11 / 5 |
| Any rule | 13,539 (0.363%) | 1,085 / 6 | 1,602 / 7 |

What this means:
- **R3 is the only informative rule**: 5 of 11 firings on primary_test are laundering (precision 0.45),
  but it covers 5 of 956 positives. All of its hits are ACH-adjacent small volume; none is a non-ACH positive.
- **R1 is near chance**: precision 0.13% on primary_test (base rate 0.11%). The label-free fit picks round
  numbers where small amounts cluster (USD 250), not a regulatory threshold, so treat R1 as a monitoring
  signal that feeds the rule-hit flag and the graph feature, not as a detector.
- **R2 is inert out of sample**: the cap forced `k1` to 662, which only the single 168,672-send account
  exceeds in train. It never fires on validation or primary_test. Lowering `k1` would breach the 0.2% cap
  on train; this is recorded for Task 1.4's ablation instead of being tuned on validation.
- Together the rules cover 7 of 956 primary_test positives (0.7%). They add context for analysts; the
  model, not the rules, carries recall.

## Graph features (Task 1.3)

Daily leakage-safe snapshots: for each day d from 2022-09-02 to 09-18, edges with timestamp in [d-7, d), self-loops dropped. A transaction on day d reads the snapshot for day d, so same-day and later edges never reach it. Six columns per side (`sender_*`, `receiver_*`): `in_degree`, `out_degree`, `fan_ratio` (in/(in+out)), `in_short_cycle` (account on a directed cycle of length <= 4), `scc_size`, `cp_rule_share` (share of counterparties that sent a rule-hit transaction before day d). Accounts missing from a snapshot get 0/false. No label or split column is read.

Real-data run (i3-8130U, 8 GB, DuckDB 1500 MB / 2 threads, temp on D:):

| Step | Wall time | Peak process memory |
| --- | --- | --- |
| `build_daily_snapshots` (17 days, 5,820,986 account-day rows) | 68.5 s | 1,441 MB |
| `attach_graph_features` (5,078,345 rows, 30 -> 42 columns) | 204.0 s | no increase over the snapshot peak |

Short cycles use the diagonals of A^2, A^3, A^4 on scipy sparse row blocks (20,000 rows); `networkx.simple_cycles(length_bound=4)` is the test oracle (6 random graphs agree). The giant strongly connected component peaks at 8,441 accounts (validation-period snapshots) and was handled without fallback.

Validation on the real output: row count and ids equal `features.parquet`; 0 nulls in the 12 new columns; degrees recomputed independently in SQL for 400 random transactions (4 values each) match exactly (0 mismatches). Test-split snapshots are far smaller than train/validation ones (max SCC 18 vs 5,016 / 8,441) because the data thins out after 09-10, so graph features are not distributed like train; Task 1.4's ablation (base vs base+graph) is where that is judged.

## Phase 009 baseline (12 Dec 2026)

The first models trained on the Phase 008 features (`data/processed/features.parquet`), under the select/final protocol in `ml/training/train_models.py`. Phase 010 (plan Task 1.4) must beat these numbers.

### Data and protocol
- **Splits** (frozen, half-open; `docs/data/split_manifest.json`):

  | Split | Rows | Positives | Prevalence |
  |---|---:|---:|---:|
  | train `[09-01, 09-08)` | 3,731,672 | 3,027 | 0.081% |
  | validation `[09-08, 09-09)` | 482,773 | 539 | 0.112% |
  | primary_test `[09-09, 09-11)` | 862,792 | 956 | 0.111% |
  | tail_stress `[09-11, 09-19)` | 1,108 | 655 | 59.1% (all ACH) |

- **Matrices:** `ml/training/export_matrices.py` writes 24 columns as memory-mapped float64. Categorical codes come from the train vocabulary only, and no category is unseen in any split. Raw amounts are dropped in favour of `log1p_` (identical tree splits). Row counts, positives and per-column nulls match Phase 008 exactly.
- **select:** every candidate is fitted on train and scored on validation. The best candidate per family is chosen by validation average precision (AP). Its operating threshold is the best-F1 cut on validation. Test files are never opened.
- **final:** scores `primary_test` and `tail_stress` once with the selected models and thresholds. A second run is refused. This was run exactly once.
- No resampling (no SMOTE, no undersampling). Imbalance is handled only through the linear model's positive-class weight grid. The gradient-boosted model (GBM) is unweighted.
- **Environment:** system Python 3.13.0, scikit-learn 1.9.0, NumPy 2.4.4, 2 threads, seed 0. The project pins scikit-learn 1.9.1 and NumPy 2.4.6 (see decisions). Selection took 1,483 s on an i3-8130U with 8 GB RAM.

### Candidates (validation)
| Candidate | Feature set | AP | ROC-AUC | Recall @0.1% | @0.5% | @1% | Fit (s) |
|---|---|---:|---:|---:|---:|---:|---:|
| format prior (train rate per `payment_format`) | format only | 0.0072 | 0.880 | 0.006 | 0.022 | 0.045 | 4 |
| **linear** SGD log-loss, α=1e-5, pos weight 1 | full | **0.1450** | 0.954 | 0.206 | 0.393 | 0.488 | 51 |
| linear α=1e-4, pos weight 20 | full | 0.1302 | 0.966 | 0.224 | 0.416 | 0.542 | 47 |
| linear α=1e-4, pos weight 20 | no calendar | 0.1071 | 0.962 | 0.184 | 0.432 | 0.545 | 98 |
| (5 other linear configs) | | 0.037–0.089 | | | | | |
| GBM 31 leaves, lr 0.1 | full | 0.3949 | 0.973 | 0.401 | 0.594 | 0.688 | 316 |
| GBM 31 leaves, lr 0.1 | no calendar | 0.4219 | 0.975 | 0.436 | 0.599 | 0.692 | 201 |
| **GBM 63 leaves, lr 0.1** (169 iterations) | **no calendar** | **0.4415** | 0.980 | 0.442 | 0.610 | 0.696 | 175 |
| GBM 127 leaves, lr 0.05 | no calendar | 0.4388 | 0.982 | 0.430 | 0.605 | 0.703 | 245 |

The "Recall @x%" columns give recall when the top x% of transactions by score are flagged. All candidates are in `ml/artifacts/phase009/candidates_validation.json` (git-ignored).

**Calendar ablation:** dropping `hour_of_day` and `day_of_week` raised GBM validation AP from 0.395 to 0.422, so the selected GBM excludes them. This confirms the feature dictionary's caution: with only 18 days of data, these columns encode calendar position rather than behaviour.

GBM settings: `HistGradientBoostingClassifier`, `min_samples_leaf=200`, `l2_regularization=1.0`, native categorical handling, and early stopping on validation loss with patience 20.

### Held-out results (run once)
Thresholds come from validation: GBM 0.1891 (probability), linear 0.6436 (decision function), prior 0.0060.

**primary_test** (956 positives):

| Model | AP | ROC-AUC | Recall @0.1% (863 alerts) | @0.5% | @1% | At threshold: alerts / TP / precision / recall |
|---|---:|---:|---:|---:|---:|---|
| format prior | 0.0064 | 0.876 | 0.001 | 0.010 | 0.023 | 119,195 / 834 / 0.007 / 0.872 |
| linear | 0.1123 | 0.949 | 0.197 | 0.335 | 0.399 | 12,188 / 408 / 0.033 / 0.427 |
| **GBM** | **0.3069** | **0.970** | **0.380** (precision 0.421) | **0.531** | **0.594** | **985 / 378 / 0.384 / 0.395** |

**tail_stress** (1,108 rows, 655 positives, all ACH; a label-shift stress test, never pooled with primary_test):

| Model | AP | ROC-AUC | At threshold: alerts / TP / precision / recall |
|---|---:|---:|---|
| format prior | 0.591 | 0.500 | 1,108 / 655 / 0.591 / 1.000 |
| linear | 0.914 | 0.927 | 315 / 282 / 0.895 / 0.431 |
| **GBM** | **0.967** | **0.962** | **412 / 395 / 0.959 / 0.603** |

### Findings that matter for Phase 010
1. **The GBM is effectively an ACH detector.** On primary_test, 834 of 956 positives are ACH. At the threshold the GBM catches 378 of them (recall 0.453). It flags none of the 122 non-ACH positives: Cheque 60, Credit Card 33, Cash 19, Bitcoin 10. Their mean score is 0.001–0.005, against 0.317 for ACH positives. The same pattern holds on validation. Rules (Task 1.2) and graph features (Task 1.3) should target non-ACH laundering.
2. **Validation-to-test drop:** GBM AP fell from 0.442 to 0.307, and precision at the threshold from 0.62 to 0.38. The validation window is a single day (539 positives), so the AP estimate is noisy. Re-check the threshold against an alert budget in Task 1.5.
3. **The linear threshold does not transfer.** The cut flagged 313 validation rows but 12,188 test rows, and precision collapsed to 0.033. Its raw decision function drifts between days. Use the linear model only as a ranking baseline (its budget metrics are stable), or calibrate it.
4. **Budgets:** at a 0.1% alert budget (863 alerts over 2 days), the GBM reaches precision 0.42 and recall 0.38 on primary_test.
5. **tail_stress** confirms that the ACH ranking holds under heavy label shift: AP 0.967 against a prevalence of 0.591.

### Limitations
- Trained on train only. Validation was used for both early stopping and model choice, and there is no refit on train+validation.
- Same-timestamp exclusion and dataset-start truncation from Phase 008 apply (`docs/data/feature_dictionary.md`).
- No calibration. GBM probabilities come from an unweighted model at 0.08% prevalence, so treat them as scores.
- The artifacts (`ml/artifacts/phase009/*.joblib`, score `.npy` files) are git-ignored and were pickled with scikit-learn 1.9.0. Load them with the same version or retrain.

### Reproduce
```
.venv\Scripts\python.exe ml\training\export_matrices.py --out D:\FraudLens_ml_work
python ml\training\train_models.py select --work D:\FraudLens_ml_work
python ml\training\train_models.py final  --work D:\FraudLens_ml_work
```
On other machines, omit `--out`/`--work` to use `FRAUDLENS_WORK_DIR`/`FraudLens_ml_work`.

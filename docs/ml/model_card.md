# FraudLens model card

Owner: Hitaksh. Phases that change the model add a section here; the newest model is listed first once Phase 010 lands.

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

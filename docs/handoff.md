# P1 handoff (Hitaksh), 12 Dec 2026

Branch `build/p1-detection`. Plan: `docs/superpowers/plans/2026-12-11-fraudlens-implementation.md`. Decisions: `docs/superpowers/decisions.md`. Rules in `CLAUDE.md` apply (no AI attribution, no push to master, tick the plan, commit per task).

## Completed (committed and pushed)
| Task | Commit | Notes |
| --- | --- | --- |
| Phase 009 baseline | `8e294a8` | model card, decisions |
| 1.1 patterns matcher | `1799bfc` | 3,209/3,209 pattern rows matched on real data |
| 1.2 rules R1-R3 | `d196022` | fitted params in `docs/ml/rule_params.json`, seeded in `0001_core.sql` |
| 1.3 graph features | see `git log` (`feat: daily leakage-safe graph features`) | real run done and validated |

## Remaining
- **1.4** XGBoost + graph candidates under select/final. Draft code exists, not run on real data, not ticked.
- **1.5** scores, alert budget, registry, model card additions. Draft code exists, not ticked.
- **1.6** synthetic KYC and memos. Draft code exists, tests pass, not ticked.
- Final P1 completion report; mark P1 "Done" in the plan only then. No PR or merge until review (user's instruction).

## Uncommitted draft code (working tree, NOT pushed)
All of it passes its own tests on synthetic data; none of it has run on real data.
| File | Task | Status |
| --- | --- | --- |
| `ml/training/train_models.py` (modified) | 1.4 | `select`/`final` stages with `PROFILES` full/quick, feature sets base/base_nocal/graph/graph_nocal, xgb screening + grid, `save_model_bundle` (model + `.meta.json` sidecar). Old Phase 009 stages kept as `select9`/`final9`. `tests/test_train_models.py` 7 passed. |
| `ml/training/export_matrices.py` (modified) | 1.4 | auto-detects graph columns, writes `ids_<split>.parquet`; default out `<work_dir>/phase010_matrices` when `--features` has "graph" in its name |
| `fraudlens/detection/score.py` + `tests/test_score.py` | 1.5 | `score_split`, `choose_budget`, `budget_table`, `register_model`. 9 passed, 1 skipped (`test_register_model_single_active` needs Docker). Untested: real matrices/model; DB insert against real Postgres. Model card additions (PR-AUC base vs base_graph, recall at K/day, tail_stress "label-shift stress test only") not written. |
| `fraudlens/synth/{kyc,memos}.py` + `tests/test_synth.py` | 1.6 | 8 passed. Not run on real data. Bands are per-currency quantiles of train-period outgoing volume with lognormal noise. |

Check before committing each: `python -m pytest tests/<file> -q` and `ruff check fraudlens tests`. Full `ml/tests` and DB tests (Docker) have not been run on this branch.

## Architectural decisions (details in decisions.md)
- Label-free tools; patterns file only in eval. Fixed half-open splits; `select` never opens test splits; `final` scores primary_test and tail_stress once and refuses a second run.
- Rules fitted on train only (<=0.2% fire rate); only R3 is informative, R1 near chance, R2 inert out of sample.
- Graph features: 7-day window `[d-7, d)`, same-day edges excluded, self-loops dropped, sparse-matrix short cycles with networkx as oracle.
- No SMOTE/undersampling; amounts never compared across currencies.
- Candidate search for 1.4 is staged (screen at depth 6 / sqrt weight, then a grid on the best base and best graph sets) instead of the full 48-fit grid. Record this deviation.

## Model results so far
- Phase 009 GBM (HistGradientBoosting, no calendar columns): validation AP 0.442; primary_test AP 0.307, ROC-AUC 0.970; tail_stress AP 0.967. Linear primary_test AP 0.112; format prior 0.006. GBM flags none of the 122 non-ACH primary_test positives.
- Rules on primary_test: any rule fires 1,602 times on 7 positives (R3: 11 fires, 5 positives).
- Graph features: not yet evaluated in a model (Task 1.4).

## Artifact locations (all git-ignored)
- `data/processed/features.parquet` (30 cols), `transactions.parquet`, `accounts.parquet`.
- `work/rule_hits.parquet` (all rows with `rule_ids`), `work/pattern_membership.parquet`, `work/graph_snapshots.parquet` (5,820,986 rows), `work/features_graph.parquet` (5,078,345 rows, 42 cols).
- Phase 009 matrices `D:\FraudLens_ml_work\`; artifacts `ml/artifacts/phase009/`.
- Scratch: `D:\FraudLens_p1_work\` (run scripts, logs, `duckdb_tmp`).

## Known issues
- `.venv` is Python 3.13, project pins 3.11; sklearn 1.10.0 / xgboost 3.2.0 differ from pins. Models may need a rerun under the pins.
- Docker is unavailable here: DB tests (including the edited `tests/test_schema.py` and the seeded R1-R3) have not run. Run them where Docker works before merge.
- Hardware: 8 GB RAM, about 0.6-0.9 GB free. Keep DuckDB at 1500MB / 2 threads, temp on D:. Close other apps for the `select` run; the full profile is about 14 XGB fits plus HGB and linear fits and will take long.
- Graph columns shift across splits (max SCC 5,016 train, 8,441 validation, 18 primary_test); check transfer in 1.4.
- GitHub: no `gh`, GitHub MCP fails to connect; the PR must be opened by the user in the browser.

## Resuming
```powershell
cd C:\Users\admin\OneDrive\Desktop\FraudLens
git status -sb; git log --oneline -5
$env:PYTHONPATH = (Get-Location).Path
$env:FRAUDLENS_DUCKDB_MEMORY_LIMIT = "1500MB"; $env:FRAUDLENS_DUCKDB_THREADS = "2"; $env:FRAUDLENS_WORK_DIR = "D:/FraudLens_p1_work"
```
1. Task 1.4: `.venv\Scripts\python.exe ml\training\export_matrices.py --features work\features_graph.parquet` (writes matrices to `<work_dir>/phase010_matrices`), then `ml\training\train_models.py select`, then `final` once. Record results in the model card, tick the plan, commit `feat: XGBoost and graph-feature candidates under select/final protocol`.
2. Task 1.5: run `score_split` for validation and primary_test with the selected model version, write model card additions, commit `feat: split scoring, alert budget, model registry and card`.
3. Task 1.6: run `generate_profiles` and `generate_memos` into `data/processed`, commit `feat: synthetic KYC profiles and memos`.
4. Update plan Progress, decisions, push, write the P1 completion report.

# FraudLens

Agentic AI Financial Crime Detection & Investigation Platform

## Team

- Kahaan Shah
- Hitaksh Thaker

## Our idea so far

FraudLens helps banks and financial institutions detect, investigate and manage suspicious financial transactions. Machine learning and rule-based detection flag suspicious activity. An AI agent then investigates each flagged case: it analyzes transaction histories, examines account relationships and retrieves relevant financial regulations. It writes an evidence-backed investigation report, and a human reviews and approves every report.

Data: the IBM AML banking transaction dataset, plus synthetic customer profiles and financial compliance documents.

Other ideas we are considering: ReconAI (payment reconciliation) and ClaimShield (insurance claim investigation).

## Who does what:

- Kahaan Shah: ideation and development
- Hitkash Thaker: ideation and development


## Running locally

Python 3.11. One-time setup (keep the virtualenv and work dir outside OneDrive):

```powershell
py -3.11 -m venv $HOME\venvs\fraudlens
& $HOME\venvs\fraudlens\Scripts\python -m pip install -e ".[ml,api,dev]"
copy .env.example .env   # then fill in the values you need
```

Tests and lint: `python -m pytest -q` and `ruff check`. Database tests start a
`pgvector/pgvector:pg16` container through testcontainers and are skipped when Docker isn't running.

### Data

The three IBM HI-Small files go in `data/raw/` (manual Kaggle download). Then:

```powershell
python ml/training/prepare_data.py
python ml/training/build_features.py --full
git show HEAD:docs/data/split_manifest.json > work/split_manifest.ref.json
python scripts/check_data.py --manifest work/split_manifest.ref.json
```

`build_features.py --full` rewrites `docs/data/split_manifest.json`, which is why the check uses the committed copy (take it before the rebuild, or from any commit, since the rebuild only changes the working tree).

### Docker Compose

```powershell
docker compose up -d --build
curl http://localhost:8000/health
docker compose exec worker celery -A fraudlens.worker.app inspect ping
```

Services: `redis`, `api` (port 8000), `worker`, `beat`, and `toolserver` (a placeholder until the MCP server lands). The processed data lives in the named volume `fraudlens-data`, mounted at `/data`. To fill it from your local `data/` folder:

```powershell
docker compose run --rm -v ./data:/src api cp -r /src/processed /data/
```

CI runs the same stack with `docker-compose.ci.yml`, which adds a local Postgres and uses test auth, a fake LLM and the fixture data in `tests/fixtures/small`.

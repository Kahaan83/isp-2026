"""Phase 009 step 1: export model matrices from features.parquet.

Runs in the project .venv (DuckDB + NumPy). Writes memory-mapped float64 ``.npy``
matrices so the training step (system Python + scikit-learn) can train without
holding the data in RAM.

Encoding is fitted on the **train split only**:
* categorical columns -> integer codes from the sorted train vocabulary;
  categories unseen in train -> NaN (treated as missing downstream);
* booleans -> 0/1; NULL numeric features stay NaN.

Raw ``amount_paid`` / ``amount_received`` are not exported: the ``log1p_`` columns
are a monotone transform of them (identical tree splits) and are the preferred
form for linear models (see docs/data/feature_dictionary.md).

Rows are ordered by (timestamp, transaction_id) inside each split. Labels are
written to separate files and are never part of X.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import duckdb
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from fraudlens.config import get_settings  # noqa: E402

DATA = get_settings().data_dir
WORK = get_settings().work_dir
FEATURES = DATA / "processed" / "features.parquet"
DEFAULT_OUT = WORK / "FraudLens_ml_work"

SPLITS = ["train", "validation", "primary_test", "tail_stress"]
CATEGORICAL = ["payment_currency", "receiving_currency", "payment_format"]
BOOLEAN = ["is_same_bank", "is_same_account", "is_cross_currency"]
NUMERIC = [
    "log1p_amount_paid",
    "log1p_amount_received",
    "hour_of_day",
    "day_of_week",
    "sender_out_count_1h",
    "sender_out_count_24h",
    "sender_in_count_1h",
    "sender_in_count_24h",
    "receiver_in_count_1h",
    "receiver_in_count_24h",
    "receiver_out_count_1h",
    "receiver_out_count_24h",
    "sender_distinct_receivers_24h",
    "receiver_distinct_senders_24h",
    "sender_secs_since_prev_out",
    "receiver_secs_since_prev_in",
    "sender_mean_paid_24h_same_ccy",
    "receiver_mean_received_24h_same_ccy",
]
COLUMNS = CATEGORICAL + BOOLEAN + NUMERIC  # 24 model columns
BATCH_ROWS = 250_000


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--features", type=Path, default=FEATURES)
    args = ap.parse_args()
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    con = duckdb.connect()
    con.execute("SET memory_limit='1GB'; SET threads=2; SET preserve_insertion_order=true")
    con.execute(f"SET temp_directory='{(out / 'duckdb_tmp').as_posix()}'")
    src = f"read_parquet('{args.features.as_posix()}')"

    # Train-only vocabularies (sorted names -> code).
    vocab: dict[str, list[str]] = {}
    for col in CATEGORICAL:
        rows = con.execute(
            f"SELECT DISTINCT {col} FROM {src} WHERE split='train' ORDER BY 1"
        ).fetchall()
        vocab[col] = [r[0] for r in rows]

    cases = []
    for col in CATEGORICAL:
        whens = " ".join(f"WHEN {col} = '{v.replace(chr(39), chr(39)*2)}' THEN {i}" for i, v in enumerate(vocab[col]))
        cases.append(f"CAST(CASE {whens} ELSE NULL END AS DOUBLE) AS {col}")
    cases += [f"CAST({c} AS DOUBLE) AS {c}" for c in BOOLEAN]
    cases += [f"CAST({c} AS DOUBLE) AS {c}" for c in NUMERIC]
    select_x = ", ".join(cases)

    meta: dict = {
        "source": str(args.features),
        "source_sha256": sha256(args.features),
        "columns": COLUMNS,
        "categorical": CATEGORICAL,
        "boolean": BOOLEAN,
        "vocab_train_only": vocab,
        "row_order": "timestamp, transaction_id within split",
        "dtype": "float64, NaN = missing or unseen category",
        "splits": {},
    }

    for split in SPLITS:
        n, pos = con.execute(
            f"SELECT count(*), sum(is_laundering) FROM {src} WHERE split=?", [split]
        ).fetchall()[0]
        X = np.lib.format.open_memmap(out / f"X_{split}.npy", mode="w+", dtype=np.float64, shape=(n, len(COLUMNS)))
        y = np.lib.format.open_memmap(out / f"y_{split}.npy", mode="w+", dtype=np.int8, shape=(n,))
        unseen = {c: 0 for c in CATEGORICAL}
        reader = con.sql(
            f"SELECT {select_x}, CAST(is_laundering AS TINYINT) AS y FROM {src} "
            f"WHERE split=? ORDER BY timestamp, transaction_id",
            params=[split],
        ).to_arrow_reader(BATCH_ROWS)
        i = 0
        for batch in reader:
            m = batch.num_rows
            for j, col in enumerate(COLUMNS):
                arr = batch.column(col).to_numpy(zero_copy_only=False)
                X[i : i + m, j] = arr
            y[i : i + m] = batch.column("y").to_numpy(zero_copy_only=False)
            i += m
        if i != n:
            raise RuntimeError(f"{split}: wrote {i} rows, expected {n}")
        for j, col in enumerate(CATEGORICAL):
            unseen[col] = int(np.isnan(X[:, j]).sum())
        if int(y.sum()) != pos:
            raise RuntimeError(f"{split}: positives {int(y.sum())} != {pos}")
        if np.isinf(X).any():
            raise RuntimeError(f"{split}: inf in X")
        X.flush(); y.flush()
        meta["splits"][split] = {
            "rows": int(n),
            "positives": int(pos),
            "unseen_category_rows": unseen,
            "nan_per_column": {c: int(np.isnan(X[:, j]).sum()) for j, c in enumerate(COLUMNS)},
        }
        del X, y
        print(f"{split}: {n} rows, {pos} positives ({time.time()-t0:.1f}s)", flush=True)

    meta["seconds"] = round(time.time() - t0, 1)
    (out / "matrix_meta.json").write_text(json.dumps(meta, indent=2))
    print(f"done in {meta['seconds']}s -> {out}")


if __name__ == "__main__":
    main()

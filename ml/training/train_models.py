"""Phase 009: baseline and gradient-boosted models on the frozen chronological splits.

Runs with a Python that has scikit-learn (the project .venv has none; this phase used
system Python 3.13 + scikit-learn 1.9.0 and installed nothing). Input: the memory-mapped
matrices written by ``export_matrices.py``.

Two stages, so the held-out data cannot influence any choice:

  select  Fit every candidate on **train**; score **validation**; choose by validation
          average precision (PR-AUC); choose the operating threshold on validation.
          Never opens primary_test or tail_stress.
  final   Load the selected models and threshold; score primary_test and tail_stress
          exactly once. Refuses to run again once test metrics exist.

No resampling (no SMOTE, no undersampling). Imbalance is handled only through an
optional positive-class weight on the linear baseline; the GBM is unweighted.
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import SGDClassifier
from sklearn.metrics import average_precision_score, roc_auc_score
from threadpoolctl import threadpool_limits

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from fraudlens.config import get_settings  # noqa: E402

DATA = get_settings().data_dir
WORK = get_settings().work_dir
DEFAULT_WORK = WORK / "FraudLens_ml_work"
DEFAULT_OUT = ROOT / "ml" / "artifacts" / "phase009"
CALENDAR = ["hour_of_day", "day_of_week"]
BUDGETS = [0.001, 0.005, 0.01]  # alert budgets: fraction of transactions flagged
CHUNK = 250_000
SEED = 0
THREADS = 2


# --------------------------------------------------------------------------- data

def load(work: Path, split: str):
    X = np.load(work / f"X_{split}.npy", mmap_mode="r")
    y = np.load(work / f"y_{split}.npy")
    return X, y


def feature_sets(columns: list[str]) -> dict[str, list[int]]:
    full = list(range(len(columns)))
    no_cal = [i for i, c in enumerate(columns) if c not in CALENDAR]
    return {"full": full, "no_calendar": no_cal}


# ------------------------------------------------------------------------ metrics

def metrics(y: np.ndarray, s: np.ndarray, threshold: float | None = None) -> dict:
    out = {
        "rows": int(len(y)),
        "positives": int(y.sum()),
        "prevalence": float(y.mean()),
        "average_precision": float(average_precision_score(y, s)),
        "roc_auc": float(roc_auc_score(y, s)),
        "budgets": {},
    }
    order = np.argsort(-s, kind="stable")
    for b in BUDGETS:
        k = max(1, int(round(b * len(y))))
        tp = int(y[order[:k]].sum())
        out["budgets"][f"top_{b:.1%}"] = {
            "alerts": k,
            "true_positives": tp,
            "precision": tp / k,
            "recall": tp / max(1, int(y.sum())),
        }
    if threshold is not None:
        out["at_threshold"] = at_threshold(y, s, threshold)
    return out


def at_threshold(y, s, t) -> dict:
    flag = s >= t
    tp = int((flag & (y == 1)).sum())
    alerts = int(flag.sum())
    p = tp / alerts if alerts else 0.0
    r = tp / max(1, int(y.sum()))
    return {"threshold": float(t), "alerts": alerts, "true_positives": tp,
            "precision": p, "recall": r, "f1": 2 * p * r / (p + r) if p + r else 0.0}


def best_f1_threshold(y, s) -> float:
    order = np.argsort(-s, kind="stable")
    ss, yy = s[order], y[order]
    tp = np.cumsum(yy)
    k = np.arange(1, len(yy) + 1)
    # only consider cut points at the end of a run of equal scores
    last = np.r_[ss[1:] != ss[:-1], True]
    p, r = tp / k, tp / yy.sum()
    with np.errstate(invalid="ignore", divide="ignore"):
        f1 = np.where(p + r > 0, 2 * p * r / (p + r), 0.0)
    f1[~last] = -1
    return float(ss[int(np.argmax(f1))])


# ------------------------------------------------------- baseline 0: format prior

class FormatPrior:
    """Score = train positive rate of the transaction's payment_format."""

    def fit(self, X, y, fmt_col: int):
        self.col = fmt_col
        codes = X[:, fmt_col]
        self.rates = {}
        for c in np.unique(codes[~np.isnan(codes)]):
            m = codes == c
            self.rates[int(c)] = float(y[m].mean())
        self.default = float(y.mean())
        return self

    def score(self, X):
        codes = X[:, self.col]
        s = np.full(len(codes), self.default)
        for c, r in self.rates.items():
            s[codes == c] = r
        return s


# ----------------------------------------------------- baseline 1: linear (SGD)

class LinearEncoder:
    """Chunk-wise design matrix for the linear model; statistics fitted on train only.

    one-hot categoricals (unseen -> all zero), booleans, cyclic hour/day, log1p of
    counts / elapsed seconds / mean amounts, missing indicators for nullable features,
    then standardisation with train mean and std.
    """

    def __init__(self, columns, vocab, keep: list[int]):
        self.columns, self.vocab, self.keep = columns, vocab, set(keep)

    def _raw(self, Xc: np.ndarray) -> np.ndarray:
        parts = []
        for j, c in enumerate(self.columns):
            if j not in self.keep:
                continue
            v = np.asarray(Xc[:, j], dtype=np.float64)
            if c in self.vocab:
                k = len(self.vocab[c])
                oh = np.zeros((len(v), k))
                ok = ~np.isnan(v)
                oh[np.nonzero(ok)[0], v[ok].astype(int)] = 1.0
                parts.append(oh)
            elif c == "hour_of_day":
                parts += [np.sin(2 * np.pi * v / 24)[:, None], np.cos(2 * np.pi * v / 24)[:, None]]
            elif c == "day_of_week":
                parts += [np.sin(2 * np.pi * v / 7)[:, None], np.cos(2 * np.pi * v / 7)[:, None]]
            elif c.startswith(("is_", "log1p_")):
                parts.append(v[:, None])
            else:  # counts, elapsed seconds, mean amounts (non-negative)
                miss = np.isnan(v)
                parts.append(np.log1p(np.where(miss, 0.0, v))[:, None])
                if c.endswith(("_prev_out", "_prev_in", "_same_ccy")):
                    parts.append(miss.astype(float)[:, None])
        return np.hstack(parts)

    def fit(self, X):
        n, s1, s2 = 0, None, None
        for i in range(0, len(X), CHUNK):
            Z = self._raw(X[i:i + CHUNK])
            s1 = Z.sum(0) if s1 is None else s1 + Z.sum(0)
            s2 = (Z ** 2).sum(0) if s2 is None else s2 + (Z ** 2).sum(0)
            n += len(Z)
        self.mean = s1 / n
        self.std = np.sqrt(np.maximum(s2 / n - self.mean ** 2, 0)) + 1e-9
        return self

    def transform(self, Xc):
        return (self._raw(Xc) - self.mean) / self.std


def fit_linear(X, y, enc: LinearEncoder, alpha: float, pos_weight: float, epochs: int = 4):
    clf = SGDClassifier(loss="log_loss", alpha=alpha, average=True, random_state=SEED)
    rng = np.random.default_rng(SEED)
    starts = np.arange(0, len(X), CHUNK)
    for _ in range(epochs):
        for i in rng.permutation(starts):
            Z = enc.transform(X[i:i + CHUNK])
            yy = y[i:i + CHUNK]
            p = rng.permutation(len(yy))
            w = np.where(yy[p] == 1, pos_weight, 1.0)
            clf.partial_fit(Z[p], yy[p], classes=[0, 1], sample_weight=w)
    return clf


def score_linear(clf, enc, X) -> np.ndarray:
    return np.concatenate([clf.decision_function(enc.transform(X[i:i + CHUNK]))
                           for i in range(0, len(X), CHUNK)])


# -------------------------------------------------------------- GBM (HistGB)

def fit_gbm(Xtr, ytr, Xva, yva, cols_idx, columns, categorical, **params):
    cat_mask = [columns[j] in categorical for j in cols_idx]
    clf = HistGradientBoostingClassifier(
        loss="log_loss", max_iter=1000, early_stopping=True, scoring="loss",
        n_iter_no_change=20, categorical_features=cat_mask, random_state=SEED,
        min_samples_leaf=200, l2_regularization=1.0, **params,
    )
    # column subsets copy; take them only when needed (full set = memmap as-is)
    sub = (lambda X: X) if len(cols_idx) == len(columns) else (lambda X: np.ascontiguousarray(X[:, cols_idx]))
    clf.fit(sub(Xtr), ytr, X_val=sub(Xva), y_val=yva)
    clf._fl_cols = cols_idx
    return clf


def score_gbm(clf, X) -> np.ndarray:
    idx = clf._fl_cols
    out = []
    for i in range(0, len(X), CHUNK):
        Xc = np.asarray(X[i:i + CHUNK])[:, idx]
        out.append(clf.predict_proba(Xc)[:, 1])
    return np.concatenate(out)


# ------------------------------------------------------------------- stages

def stage_select(work: Path, out: Path) -> None:
    meta = json.loads((work / "matrix_meta.json").read_text())
    columns, cat, vocab = meta["columns"], meta["categorical"], meta["vocab_train_only"]
    fsets = feature_sets(columns)
    Xtr, ytr = load(work, "train")
    Xva, yva = load(work, "validation")
    log, cands = [], {}
    t0 = time.time()

    def record(name, family, fset, params, s, secs, extra=None):
        m = metrics(yva, s)
        row = {"name": name, "family": family, "feature_set": fset, "params": params,
               "fit_seconds": round(secs, 1), "validation": m, **(extra or {})}
        log.append(row)
        print(f"[{time.time()-t0:7.1f}s] {name:38s} AP={m['average_precision']:.4f} "
              f"AUC={m['roc_auc']:.4f} R@0.5%={m['budgets']['top_0.5%']['recall']:.3f}", flush=True)
        return row

    # baseline 0
    t = time.time()
    prior = FormatPrior().fit(Xtr, ytr, columns.index("payment_format"))
    record("format_prior", "prior", "payment_format", {}, prior.score(Xva), time.time() - t,
           {"rates": prior.rates})
    cands["format_prior"] = prior

    # baseline 1: linear
    for fset in ["full", "no_calendar"]:
        enc = LinearEncoder(columns, {c: vocab[c] for c in cat}, fsets[fset]).fit(Xtr)
        for alpha in [1e-5, 1e-4]:
            for pw in [1.0, 20.0]:
                t = time.time()
                clf = fit_linear(Xtr, ytr, enc, alpha, pw)
                name = f"linear_{fset}_a{alpha:g}_pw{pw:g}"
                record(name, "linear", fset, {"alpha": alpha, "pos_weight": pw, "epochs": 4},
                       score_linear(clf, enc, Xva), time.time() - t)
                cands[name] = (clf, enc)

    # GBM: feature-set ablation, then capacity on the better set
    def gbm(fset, leaves, lr):
        t = time.time()
        clf = fit_gbm(Xtr, ytr, Xva, yva, fsets[fset], columns, cat,
                      max_leaf_nodes=leaves, learning_rate=lr)
        name = f"gbm_{fset}_l{leaves}_lr{lr:g}"
        record(name, "gbm", fset, {"max_leaf_nodes": leaves, "learning_rate": lr,
                                   "min_samples_leaf": 200, "l2_regularization": 1.0},
               score_gbm(clf, Xva), time.time() - t, {"n_iter": int(clf.n_iter_)})
        cands[name] = clf
        return name

    a = gbm("full", 31, 0.1)
    b = gbm("no_calendar", 31, 0.1)
    ap = {r["name"]: r["validation"]["average_precision"] for r in log}
    best_set = "full" if ap[a] >= ap[b] else "no_calendar"
    gbm(best_set, 63, 0.1)
    gbm(best_set, 127, 0.05)

    # choose per family by validation AP; thresholds from validation
    sel = {}
    for fam in ["prior", "linear", "gbm"]:
        rows = [r for r in log if r["family"] == fam]
        best = max(rows, key=lambda r: r["validation"]["average_precision"])
        model = cands[best["name"]]
        if fam == "prior":
            s = model.score(Xva)
        elif fam == "linear":
            s = score_linear(*model, Xva)
        else:
            s = score_gbm(model, Xva)
        thr = best_f1_threshold(yva, s)
        sel[fam] = {"name": best["name"], "threshold_best_f1_on_validation": thr,
                    "validation": metrics(yva, s, thr)}
        joblib.dump(model, out / f"model_{fam}.joblib")
        np.save(out / f"scores_validation_{fam}.npy", s.astype(np.float32))

    out.joinpath("candidates_validation.json").write_text(json.dumps(log, indent=2))
    out.joinpath("selection.json").write_text(json.dumps({
        "selected": sel,
        "criterion": "validation average precision; threshold = best F1 on validation",
        "gbm_feature_set_ablation": {"full": ap[a], "no_calendar": ap[b], "chosen": best_set},
        "env": env_info(), "matrix_source_sha256": meta["source_sha256"],
        "seconds": round(time.time() - t0, 1),
    }, indent=2))
    print(f"select done in {time.time()-t0:.1f}s")


def stage_final(work: Path, out: Path, force: bool) -> None:
    dest = out / "metrics_heldout.json"
    if dest.exists() and not force:
        raise SystemExit(f"{dest} exists: held-out splits were already scored once. Refusing.")
    meta = json.loads((work / "matrix_meta.json").read_text())
    sel = json.loads((out / "selection.json").read_text())["selected"]
    fmt_col = meta["columns"].index("payment_format")
    fmt_names = meta["vocab_train_only"]["payment_format"]
    res = {}
    for split in ["primary_test", "tail_stress"]:
        X, y = load(work, split)
        res[split] = {}
        for fam, info in sel.items():
            model = joblib.load(out / f"model_{fam}.joblib")
            if fam == "prior":
                s = model.score(X)
            elif fam == "linear":
                s = score_linear(*model, X)
            else:
                s = score_gbm(model, X)
            thr = info["threshold_best_f1_on_validation"]
            m = metrics(y, s, thr)
            fmt = np.asarray(X[:, fmt_col])
            m["by_payment_format_at_threshold"] = {
                fmt_names[int(c)]: at_threshold(y[fmt == c], s[fmt == c], thr)
                for c in np.unique(fmt[~np.isnan(fmt)]) if (y[fmt == c]).sum() > 0
            }
            res[split][fam] = {"model": info["name"], **m}
            np.save(out / f"scores_{split}_{fam}.npy", s.astype(np.float32))
            print(f"{split:13s} {fam:6s} AP={m['average_precision']:.4f} AUC={m['roc_auc']:.4f} "
                  f"P={m['at_threshold']['precision']:.3f} R={m['at_threshold']['recall']:.3f}", flush=True)
    dest.write_text(json.dumps({"heldout": res, "env": env_info()}, indent=2))


def env_info() -> dict:
    return {"python": platform.python_version(), "sklearn": sklearn.__version__,
            "numpy": np.__version__, "threads": THREADS, "seed": SEED}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["select", "final"])
    ap.add_argument("--work", type=Path, default=DEFAULT_WORK)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    with threadpool_limits(THREADS):
        if a.stage == "select":
            stage_select(a.work, a.out)
        else:
            stage_final(a.work, a.out, a.force)


if __name__ == "__main__":
    main()

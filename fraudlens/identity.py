"""Canonical account keys: re-exports ml/training/account_identity.py (Hitaksh's, the one source).

ml/ is not an installed package, so the module is loaded from the repo by path. REPO is the repo
root locally and /app in the image, where ml/ is copied too.
"""

from __future__ import annotations

import importlib.util

from fraudlens.config import REPO

_spec = importlib.util.spec_from_file_location(
    "fraudlens._account_identity", REPO / "ml" / "training" / "account_identity.py"
)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)

normalize_bank_id = _module.normalize_bank_id
canonical_account_key = _module.canonical_account_key
normalized_bank_id_sql = _module.normalized_bank_id_sql
canonical_account_key_sql = _module.canonical_account_key_sql

__all__ = [
    "canonical_account_key",
    "canonical_account_key_sql",
    "normalize_bank_id",
    "normalized_bank_id_sql",
]

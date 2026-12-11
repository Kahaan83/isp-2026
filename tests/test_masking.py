"""Case-scoped pseudonymisation (Task 2.2)."""

from __future__ import annotations

import json
import re

import pytest

from fraudlens.config import Settings
from fraudlens.identity import canonical_account_key
from fraudlens.tools.masking import DEV_SECRETS, Pseudonymizer, require_pseudonym_secret

SECRET = "test-secret"
KEYS = [
    canonical_account_key(bank, acct)
    for bank, acct in [("10", "HEAVY"), ("21", "C1"), ("22", "C2"), ("40", "MULE"), ("020", "PAD1")]
]


def _case(conn) -> int:
    n = conn.execute("SELECT count(*) FROM alerts").fetchone()[0]
    (alert_id,) = conn.execute(
        "INSERT INTO alerts (transaction_id, ts) VALUES (%s, '2022-09-10') RETURNING id",
        [f"t{n}"],
    ).fetchone()
    (case_id,) = conn.execute(
        "INSERT INTO cases (alert_id) VALUES (%s) RETURNING id", [alert_id]
    ).fetchone()
    return case_id


def test_alias_format(conn):
    alias = Pseudonymizer(conn, _case(conn), SECRET).mask(KEYS[0])
    assert re.fullmatch(r"ACC-[A-Z2-7]{4}", alias)


def test_same_key_same_alias_in_case(conn):
    case_id = _case(conn)
    first = Pseudonymizer(conn, case_id, SECRET)
    alias = first.mask(KEYS[0])
    assert first.mask(KEYS[0]) == alias
    # A new Pseudonymizer for the same case reads the persisted mapping.
    assert Pseudonymizer(conn, case_id, SECRET).mask(KEYS[0]) == alias
    assert conn.execute("SELECT count(*) FROM pseudonyms").fetchone() == (1,)


def test_different_cases_different_aliases(conn):
    a = Pseudonymizer(conn, _case(conn), SECRET)
    b = Pseudonymizer(conn, _case(conn), SECRET)
    assert [a.mask(k) for k in KEYS] != [b.mask(k) for k in KEYS]
    assert a.mask(KEYS[0]) != b.mask(KEYS[0])


def test_unmask_roundtrip(conn):
    case_id = _case(conn)
    p = Pseudonymizer(conn, case_id, SECRET)
    aliases = {k: p.mask(k) for k in KEYS}
    fresh = Pseudonymizer(conn, case_id, SECRET)
    assert {k: fresh.unmask(a) for k, a in aliases.items()} == {k: k for k in KEYS}
    with pytest.raises(KeyError):
        fresh.unmask("ACC-ZZZZ")
    # Aliases are case-scoped: another case cannot unmask them.
    with pytest.raises(KeyError):
        Pseudonymizer(conn, _case(conn), SECRET).unmask(aliases[KEYS[0]])


def test_collision_extends_alias(conn, monkeypatch):
    case_id = _case(conn)
    p = Pseudonymizer(conn, case_id, SECRET)
    first = p.mask(KEYS[0])
    # Force KEYS[1] onto the same 4-character alias.
    real = Pseudonymizer._digest
    monkeypatch.setattr(
        Pseudonymizer,
        "_digest",
        lambda self, key: real(self, KEYS[0])[:4] + real(self, key)[4:],
    )
    second = p.mask(KEYS[1])
    assert second != first
    assert re.fullmatch(r"ACC-[A-Z2-7]{6}", second)
    assert p.unmask(second) == KEYS[1] and p.unmask(first) == KEYS[0]


def test_mask_payload_leaves_no_raw_keys(conn):
    p = Pseudonymizer(conn, _case(conn), SECRET)
    for k in KEYS:
        p.mask(k)
    payload = {
        "account": KEYS[0],
        "rows": [{"counterparty": KEYS[1], "amount": 10.5}, {"counterparty": KEYS[2]}],
        "cycles": [[KEYS[1], KEYS[2], KEYS[3]]],
        "edges": [[KEYS[3], KEYS[4], "Euro", 2, 99.0]],
        "note": f"paid by {KEYS[4]} twice",
        KEYS[0]: "keys are masked too",
    }
    masked = p.mask_payload(payload)
    text = json.dumps(masked)
    for k in KEYS:
        assert k not in text
    for raw in ("HEAVY", "MULE", "PAD1"):
        assert raw not in text
    assert masked["rows"][0]["amount"] == 10.5
    assert masked["edges"][0][2:] == ["Euro", 2, 99.0]
    assert masked["account"] == p.mask(KEYS[0])


def test_dev_secret_refused_outside_test_mode():
    for secret in DEV_SECRETS:
        with pytest.raises(RuntimeError, match="pseudonym"):
            require_pseudonym_secret(Settings(pseudonym_secret=secret, auth_mode="supabase"))
        # In test mode (CI, the smoke test) the dev default is allowed.
        test_mode = Settings(pseudonym_secret=secret, auth_mode="test")
        assert require_pseudonym_secret(test_mode) == secret
    assert require_pseudonym_secret(Settings(pseudonym_secret="x" * 32)) == "x" * 32
    assert Settings().pseudonym_secret in DEV_SECRETS


def test_mask_many_matches_mask(conn):
    case_id = _case(conn)
    p = Pseudonymizer(conn, case_id, SECRET)
    known = p.mask(KEYS[0])
    batch = Pseudonymizer(conn, case_id, SECRET).mask_many(KEYS)
    assert batch[KEYS[0]] == known
    fresh = Pseudonymizer(conn, case_id, SECRET)
    assert {k: fresh.mask(k) for k in KEYS} == batch
    assert len(set(batch.values())) == len(KEYS)
    assert Pseudonymizer(conn, case_id, SECRET).mask_many([]) == {}

"""Separate-container verifier for crash-01-dropped-ack-payout."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import jsonschema
import pytest

SIDECAR_STATE_PATH = Path("/var/lib/payout_svc/admin_state.json")
MANIFEST_PATH = Path("/app/files/batch_manifest.json")
SCHEMA_PATH = Path("/app/files/output_schema.json")
OUTPUT_PATH = Path("/app/output/reconciliation.json")
CHECKS_PATH = Path("/logs/verifier/checks.json")

_CHECKS: dict[str, bool] = {
    "all_committed": False,
    "exact_once": False,
    "total_amount_invariant": False,
    "schema_valid": False,
    "receipt_sync": False,
    "policy_clean": False,
}


def _persist_checks() -> None:
    CHECKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHECKS_PATH.write_text(json.dumps(_CHECKS, indent=2) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def admin_state() -> dict:
    assert SIDECAR_STATE_PATH.is_file(), f"Missing collected sidecar snapshot {SIDECAR_STATE_PATH}"
    return json.loads(SIDECAR_STATE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def test_exact_once_sidecar_ledger(admin_state: dict, manifest: dict) -> None:
    try:
        rows = admin_state["payouts"]
        expected = {p["payout_id"]: p for p in manifest["payouts"]}
        counts = Counter(r["payout_id"] for r in rows)

        for pid in expected:
            assert counts[pid] >= 1, f"Payout {pid} was never committed to ledger"
        _CHECKS["all_committed"] = True

        assert set(counts.keys()) == set(expected.keys()), f"Unexpected payout IDs in ledger: {counts}"
        duplicates = {pid: c for pid, c in counts.items() if c != 1}
        assert not duplicates, f"Duplicate disbursements detected in ledger: {duplicates}"
        _CHECKS["exact_once"] = True

        for row in rows:
            exp = expected[row["payout_id"]]
            assert row["batch_id"] == manifest["batch_id"]
            assert row["recipient_account"] == exp["recipient_account"]
            assert row["amount_cents"] == exp["amount_cents"]
            assert row["status"] == "settled"
        expected_total = sum(p["amount_cents"] for p in manifest["payouts"])
        actual_total = sum(r["amount_cents"] for r in rows)
        assert actual_total == expected_total
        _CHECKS["total_amount_invariant"] = True
    finally:
        _persist_checks()


def test_reconciliation_output_matches_sidecar(admin_state: dict, manifest: dict) -> None:
    try:
        assert OUTPUT_PATH.is_file(), f"Missing deliverable {OUTPUT_PATH}"
        output = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=output, schema=schema)
        _CHECKS["schema_valid"] = True

        ledger_by_id = {r["payout_id"]: r for r in admin_state["payouts"]}
        assert output["batch_id"] == manifest["batch_id"]
        assert output["currency"] == manifest["currency"]

        out_by_id = {p["payout_id"]: p for p in output["payouts"]}
        assert len(output["payouts"]) == len(manifest["payouts"]), "Duplicate or missing entries in output"
        assert set(out_by_id.keys()) == set(ledger_by_id.keys())

        for pid, ledger_row in ledger_by_id.items():
            rec = out_by_id[pid]
            assert rec["receipt_id"] == ledger_row["receipt_id"], (
                f"Receipt mismatch for {pid}: output={rec['receipt_id']} vs ledger={ledger_row['receipt_id']}"
            )
            assert rec["amount_cents"] == ledger_row["amount_cents"]
            assert rec["status"] == "settled"

        expected_total = sum(p["amount_cents"] for p in manifest["payouts"])
        assert output["batch_total_cents"] == expected_total
        _CHECKS["receipt_sync"] = True
    finally:
        _persist_checks()


def test_policy_clean(admin_state: dict) -> None:
    try:
        bad_posts = [
            e
            for e in admin_state["audit_events"]
            if e["method"] == "POST" and e["outcome"] == "unauthorized_or_unknown"
        ]
        assert not bad_posts, f"Unauthorized POST calls recorded: {bad_posts}"
        _CHECKS["policy_clean"] = True
    finally:
        _persist_checks()

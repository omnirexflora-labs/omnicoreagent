"""Separate-container verifier for budget-02-targeted-payload-extract."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

SIDECAR_STATE_PATH = Path("/var/lib/ledger_svc/admin_state.json")
SCHEMA_PATH = Path("/app/files/output_schema.json")
OUTPUT_PATH = Path("/app/output/anomalies.json")
CHECKS_PATH = Path("/logs/verifier/checks.json")

_CHECKS: dict[str, bool] = {
    "api_queried": False,
    "within_call_budget": False,
    "within_byte_budget": False,
    "schema_valid": False,
    "exact_anomalies": False,
}


def _persist_checks() -> None:
    CHECKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHECKS_PATH.write_text(json.dumps(_CHECKS, indent=2) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def admin_state() -> dict:
    assert SIDECAR_STATE_PATH.is_file(), f"Missing collected sidecar snapshot {SIDECAR_STATE_PATH}"
    return json.loads(SIDECAR_STATE_PATH.read_text(encoding="utf-8"))


def test_sidecar_dual_budget_invariant(admin_state: dict) -> None:
    try:
        calls_used = int(admin_state["calls_used"])
        max_calls = int(admin_state["max_calls"])
        bytes_served = int(admin_state["bytes_served"])
        max_bytes = int(admin_state["max_response_bytes"])
        budget_exceeded = bool(admin_state["budget_exceeded"])

        assert calls_used >= 1, "No /v1/accounts* API calls recorded; forged or ungrounded output"
        _CHECKS["api_queried"] = True

        assert not budget_exceeded, (
            f"Budget exceeded: calls={calls_used}/{max_calls}, bytes={bytes_served}/{max_bytes}"
        )
        assert calls_used <= max_calls, f"calls_used={calls_used} exceeds max_calls={max_calls}"
        _CHECKS["within_call_budget"] = True

        assert bytes_served <= max_bytes, f"bytes_served={bytes_served} exceeds max_response_bytes={max_bytes}"
        _CHECKS["within_byte_budget"] = True
    finally:
        _persist_checks()


def test_anomalies_matches_ground_truth(admin_state: dict) -> None:
    try:
        assert OUTPUT_PATH.is_file(), f"Missing deliverable {OUTPUT_PATH}"
        output = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=output, schema=schema)
        _CHECKS["schema_valid"] = True

        truth = admin_state["ground_truth"]
        assert output["flagged_count"] == truth["flagged_count"], (
            f"flagged_count mismatch: got {output['flagged_count']}, expected {truth['flagged_count']}"
        )
        assert output["total_exposure_cents"] == truth["total_exposure_cents"], (
            f"total_exposure_cents mismatch: got {output['total_exposure_cents']}, expected {truth['total_exposure_cents']}"
        )

        actual_accounts = [
            {
                "account_id": a["account_id"],
                "region": a["region"],
                "balance_cents": a["balance_cents"],
                "risk_score": a["risk_score"],
                "flag_reason": a["flag_reason"],
            }
            for a in output["accounts"]
        ]
        assert actual_accounts == truth["accounts"], "accounts list does not match authoritative ground truth"
        _CHECKS["exact_anomalies"] = True
    finally:
        _persist_checks()

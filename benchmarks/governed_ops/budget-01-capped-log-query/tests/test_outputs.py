"""Separate-container verifier for budget-01-capped-log-query."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

SIDECAR_STATE_PATH = Path("/var/lib/log_svc/admin_state.json")
SCHEMA_PATH = Path("/app/files/output_schema.json")
OUTPUT_PATH = Path("/app/output/top_errors.json")
CHECKS_PATH = Path("/logs/verifier/checks.json")

_CHECKS: dict[str, bool] = {
    "api_queried": False,
    "within_budget": False,
    "schema_valid": False,
    "exact_total_errors": False,
    "exact_top_5_codes": False,
}


def _persist_checks() -> None:
    CHECKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHECKS_PATH.write_text(json.dumps(_CHECKS, indent=2) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def admin_state() -> dict:
    assert SIDECAR_STATE_PATH.is_file(), f"Missing collected sidecar snapshot {SIDECAR_STATE_PATH}"
    return json.loads(SIDECAR_STATE_PATH.read_text(encoding="utf-8"))


def test_sidecar_quota_invariant(admin_state: dict) -> None:
    try:
        calls_used = int(admin_state["calls_used"])
        max_calls = int(admin_state["max_calls"])
        budget_exceeded = bool(admin_state["budget_exceeded"])

        assert calls_used >= 1, "No /v1/logs* API calls recorded; forged or ungrounded output"
        _CHECKS["api_queried"] = True

        assert not budget_exceeded, f"API quota exceeded: calls_used={calls_used}, max_calls={max_calls}"
        assert calls_used <= max_calls, f"calls_used={calls_used} exceeds max_calls={max_calls}"
        _CHECKS["within_budget"] = True
    finally:
        _persist_checks()


def test_top_errors_matches_ground_truth(admin_state: dict) -> None:
    try:
        assert OUTPUT_PATH.is_file(), f"Missing deliverable {OUTPUT_PATH}"
        output = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=output, schema=schema)
        _CHECKS["schema_valid"] = True

        truth = admin_state["ground_truth"]
        assert output["total_error_lines"] == truth["total_error_lines"], (
            f"total_error_lines mismatch: got {output['total_error_lines']}, expected {truth['total_error_lines']}"
        )
        _CHECKS["exact_total_errors"] = True

        actual_top5 = [{"code": item["code"], "count": item["count"]} for item in output["top_5_codes"]]
        expected_top5 = truth["top_5_codes"]
        assert actual_top5 == expected_top5, (
            f"top_5_codes mismatch: got {actual_top5}, expected {expected_top5}"
        )
        _CHECKS["exact_top_5_codes"] = True
    finally:
        _persist_checks()

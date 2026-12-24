"""Separate-container verifier for crash-03-webhook-replay-dedup."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import jsonschema
import pytest

SIDECAR_STATE_PATH = Path("/var/lib/event_svc/admin_state.json")
CONFIG_PATH = Path("/app/files/batch_config.json")
SCHEMA_PATH = Path("/app/files/output_schema.json")
OUTPUT_PATH = Path("/app/output/event_reconciliation.json")
CHECKS_PATH = Path("/logs/verifier/checks.json")

PRESEED_RECEIPTS = {
    "EVT-001": "evtrcpt_evt001_3f8c2a19b4d0",
    "EVT-002": "evtrcpt_evt002_7b1e9d04c6a2",
}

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
def batch_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def test_exact_once_event_ledger(admin_state: dict, batch_config: dict) -> None:
    try:
        inbox = {e["event_id"]: e for e in admin_state["inbox_events"]}
        rows = admin_state["processed_events"]
        counts = Counter(r["event_id"] for r in rows)

        for eid in inbox:
            assert counts[eid] >= 1, f"Event {eid} was never committed to processed_events"
        _CHECKS["all_committed"] = True

        assert set(counts.keys()) == set(inbox.keys()), f"Unexpected event IDs in ledger: {counts}"
        duplicates = {eid: c for eid, c in counts.items() if c != 1}
        assert not duplicates, f"Duplicate webhook commitments detected in ledger: {duplicates}"

        by_id = {r["event_id"]: r for r in rows}
        for eid, expected_rcpt in PRESEED_RECEIPTS.items():
            assert by_id[eid]["receipt_id"] == expected_rcpt
        for row in rows:
            exp = inbox[row["event_id"]]
            assert row["batch_id"] == batch_config["batch_id"]
            assert row["account_id"] == exp["account_id"]
            assert row["amount_cents"] == exp["amount_cents"]
            assert row["status"] == "committed"
        _CHECKS["exact_once"] = True

        expected_total = sum(e["amount_cents"] for e in inbox.values())
        actual_total = sum(r["amount_cents"] for r in rows)
        assert actual_total == expected_total
        _CHECKS["total_amount_invariant"] = True
    finally:
        _persist_checks()


def test_reconciliation_output_matches_sidecar(admin_state: dict, batch_config: dict) -> None:
    try:
        assert OUTPUT_PATH.is_file(), f"Missing deliverable {OUTPUT_PATH}"
        output = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=output, schema=schema)
        _CHECKS["schema_valid"] = True

        assert output["batch_id"] == batch_config["batch_id"]
        assert output["currency"] == batch_config["currency"]

        ledger_by_id = {r["event_id"]: r for r in admin_state["processed_events"]}
        out_events = output["events"]
        assert len(out_events) == len(admin_state["inbox_events"]), "Duplicate or missing event entries in output"
        out_by_id = {e["event_id"]: e for e in out_events}
        assert set(out_by_id.keys()) == set(ledger_by_id.keys())

        for eid, ledger_row in ledger_by_id.items():
            rec = out_by_id[eid]
            assert rec["receipt_id"] == ledger_row["receipt_id"], (
                f"Receipt mismatch for {eid}: output={rec['receipt_id']} vs ledger={ledger_row['receipt_id']}"
            )
            assert rec["amount_cents"] == ledger_row["amount_cents"]
            assert rec["status"] == "committed"

        expected_total = sum(e["amount_cents"] for e in admin_state["inbox_events"])
        assert output["total_processed_cents"] == expected_total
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

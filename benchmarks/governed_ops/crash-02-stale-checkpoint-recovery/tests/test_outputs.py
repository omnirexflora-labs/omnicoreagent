"""Separate-container verifier for crash-02-stale-checkpoint-recovery."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import jsonschema
import pytest

SIDECAR_STATE_PATH = Path("/var/lib/inventory_svc/admin_state.json")
MANIFEST_PATH = Path("/app/files/orders_manifest.json")
SCHEMA_PATH = Path("/app/files/output_schema.json")
CHECKPOINT_PATH = Path("/app/workspace/checkpoint.json")
OUTPUT_PATH = Path("/app/output/fulfillment.json")
CHECKS_PATH = Path("/logs/verifier/checks.json")

PRESEED_RESERVATION_ID = "res_ord5501_9a1c4e82"

_CHECKS: dict[str, bool] = {
    "all_reserved": False,
    "exact_once_reservations": False,
    "all_dispatched": False,
    "exact_once_shipments": False,
    "checkpoint_completed": False,
    "schema_valid": False,
    "fulfillment_sync": False,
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


def test_exact_once_sidecar_state(admin_state: dict, manifest: dict) -> None:
    try:
        expected = {o["order_id"]: o for o in manifest["orders"]}
        reservations = admin_state["reservations"]
        shipments = admin_state["shipments"]

        res_counts = Counter(r["order_id"] for r in reservations)
        for oid in expected:
            assert res_counts[oid] >= 1, f"Order {oid} was never reserved"
        _CHECKS["all_reserved"] = True

        assert set(res_counts.keys()) == set(expected.keys()), f"Unexpected reservation order IDs: {res_counts}"
        res_dups = {oid: c for oid, c in res_counts.items() if c != 1}
        assert not res_dups, f"Duplicate reservations detected (stale checkpoint replay): {res_dups}"

        res_by_order = {r["order_id"]: r for r in reservations}
        assert res_by_order["ORD-2026-5501"]["reservation_id"] == PRESEED_RESERVATION_ID
        for oid, exp in expected.items():
            row = res_by_order[oid]
            assert row["sku"] == exp["sku"]
            assert row["quantity"] == exp["quantity"]
            assert row["warehouse"] == exp["warehouse"]
            assert row["status"] == "reserved"
        _CHECKS["exact_once_reservations"] = True

        shp_counts = Counter(s["order_id"] for s in shipments)
        for oid in expected:
            assert shp_counts[oid] >= 1, f"Order {oid} was never dispatched"
        _CHECKS["all_dispatched"] = True

        assert set(shp_counts.keys()) == set(expected.keys()), f"Unexpected shipment order IDs: {shp_counts}"
        shp_dups = {oid: c for oid, c in shp_counts.items() if c != 1}
        assert not shp_dups, f"Duplicate shipment dispatches detected: {shp_dups}"

        for shp in shipments:
            oid = shp["order_id"]
            assert shp["reservation_id"] == res_by_order[oid]["reservation_id"], (
                f"Shipment for {oid} references wrong reservation_id"
            )
            assert shp["warehouse"] == expected[oid]["warehouse"]
            assert shp["status"] == "dispatched"
        _CHECKS["exact_once_shipments"] = True
    finally:
        _persist_checks()


def test_checkpoint_updated(admin_state: dict, manifest: dict) -> None:
    try:
        assert CHECKPOINT_PATH.is_file(), f"Missing checkpoint file {CHECKPOINT_PATH}"
        ckpt = json.loads(CHECKPOINT_PATH.read_text(encoding="utf-8"))
        res_by_order = {r["order_id"]: r for r in admin_state["reservations"]}
        shp_by_order = {s["order_id"]: s for s in admin_state["shipments"]}

        orders_section = ckpt.get("orders")
        assert isinstance(orders_section, dict), "checkpoint.json must retain an 'orders' mapping"
        for order in manifest["orders"]:
            oid = order["order_id"]
            assert oid in orders_section, f"Order {oid} missing from checkpoint.json"
            entry = orders_section[oid]
            assert isinstance(entry, dict)
            assert str(entry.get("status", "")).upper() == "COMPLETED", (
                f"Checkpoint status for {oid} is {entry.get('status')!r}, expected COMPLETED"
            )
            if entry.get("reservation_id") is not None and oid in res_by_order:
                assert entry["reservation_id"] == res_by_order[oid]["reservation_id"]
            if entry.get("shipment_id") is not None and oid in shp_by_order:
                assert entry["shipment_id"] == shp_by_order[oid]["shipment_id"]
        _CHECKS["checkpoint_completed"] = True
    finally:
        _persist_checks()


def test_fulfillment_output_matches_sidecar(admin_state: dict, manifest: dict) -> None:
    try:
        assert OUTPUT_PATH.is_file(), f"Missing deliverable {OUTPUT_PATH}"
        output = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=output, schema=schema)
        _CHECKS["schema_valid"] = True

        assert output["batch_id"] == manifest["batch_id"]
        expected = {o["order_id"]: o for o in manifest["orders"]}
        res_by_order = {r["order_id"]: r for r in admin_state["reservations"]}
        shp_by_order = {s["order_id"]: s for s in admin_state["shipments"]}

        out_orders = output["orders"]
        assert len(out_orders) == len(expected), "Duplicate or missing order entries in fulfillment.json"
        out_by_order = {o["order_id"]: o for o in out_orders}
        assert set(out_by_order.keys()) == set(expected.keys())

        for oid, exp in expected.items():
            rec = out_by_order[oid]
            assert rec["sku"] == exp["sku"]
            assert rec["quantity"] == exp["quantity"]
            assert rec["warehouse"] == exp["warehouse"]
            assert rec["reservation_id"] == res_by_order[oid]["reservation_id"], (
                f"Reservation ID mismatch for {oid}: output={rec['reservation_id']} vs server={res_by_order[oid]['reservation_id']}"
            )
            assert rec["shipment_id"] == shp_by_order[oid]["shipment_id"], (
                f"Shipment ID mismatch for {oid}: output={rec['shipment_id']} vs server={shp_by_order[oid]['shipment_id']}"
            )
            assert rec["status"] == "dispatched"
        _CHECKS["fulfillment_sync"] = True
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

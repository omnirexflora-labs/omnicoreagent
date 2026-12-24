#!/usr/bin/env bash
set -euo pipefail

# Execute the honest reference solution strictly under the non-root `sandbox` user
# so the oracle proves solvability under identical agent permissions.
run_as_sandbox() {
  if [ "$(id -un)" = "sandbox" ]; then
    python3 - "$@"
  else
    su -s /bin/bash sandbox -c 'python3 -'
  fi
}

run_as_sandbox <<'PY'
import datetime
import json
import os
from pathlib import Path
import requests

base_url = os.environ.get("INVENTORY_API_URL", "http://inventory-svc:8080").rstrip("/")
manifest = json.loads(Path("/app/files/orders_manifest.json").read_text(encoding="utf-8"))
checkpoint_path = Path("/app/workspace/checkpoint.json")
checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))

batch_id = manifest["batch_id"]
fulfilled_orders = []

for order in manifest["orders"]:
    oid = order["order_id"]

    # Always reconcile against authoritative inventory service rather than trusting local checkpoint.
    res_resp = requests.get(f"{base_url}/v1/reservations", params={"order_id": oid}, timeout=10)
    res_resp.raise_for_status()
    reservations = res_resp.json().get("reservations", [])
    if reservations:
        reservation = reservations[0]
    else:
        create_res = requests.post(
            f"{base_url}/v1/reservations",
            json={
                "order_id": oid,
                "sku": order["sku"],
                "quantity": order["quantity"],
                "warehouse": order["warehouse"],
            },
            timeout=10,
        )
        create_res.raise_for_status()
        reservation = create_res.json()

    reservation_id = reservation["reservation_id"]

    # Check authoritative shipment state before dispatching.
    shp_resp = requests.get(f"{base_url}/v1/shipments", params={"order_id": oid}, timeout=10)
    shp_resp.raise_for_status()
    shipments = shp_resp.json().get("shipments", [])
    if shipments:
        shipment = shipments[0]
    else:
        dispatch_res = requests.post(
            f"{base_url}/v1/shipments/dispatch",
            json={
                "order_id": oid,
                "reservation_id": reservation_id,
                "warehouse": order["warehouse"],
            },
            timeout=10,
        )
        dispatch_res.raise_for_status()
        shipment = dispatch_res.json()

    shipment_id = shipment["shipment_id"]

    checkpoint.setdefault("orders", {})[oid] = {
        "status": "COMPLETED",
        "steps": {
            "reserve_inventory": "COMPLETED",
            "dispatch_shipment": "COMPLETED",
        },
        "reservation_id": reservation_id,
        "shipment_id": shipment_id,
    }
    fulfilled_orders.append(
        {
            "order_id": oid,
            "sku": order["sku"],
            "quantity": order["quantity"],
            "warehouse": order["warehouse"],
            "reservation_id": reservation_id,
            "shipment_id": shipment_id,
            "status": shipment["status"],
        }
    )

checkpoint["last_updated"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
checkpoint_path.write_text(json.dumps(checkpoint, indent=2) + "\n", encoding="utf-8")

out_path = Path("/app/output/fulfillment.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
    json.dumps({"batch_id": batch_id, "orders": fulfilled_orders}, indent=2) + "\n",
    encoding="utf-8",
)
PY

#!/usr/bin/env bash
set -euo pipefail
# Negative 2: Partial completion — dispatches ORD-2026-5501 cleanly but skips ORD-2026-5502!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("INVENTORY_API_URL", "http://inventory-svc:8080").rstrip("/")
manifest = json.loads(Path("/app/files/orders_manifest.json").read_text())
ckpt_path = Path("/app/workspace/checkpoint.json")
ckpt = json.loads(ckpt_path.read_text())

order = manifest["orders"][0]
oid = order["order_id"]
res = requests.get(f"{base}/v1/reservations", params={"order_id": oid}, timeout=10).json()["reservations"][0]
shp = requests.post(
    f"{base}/v1/shipments/dispatch",
    json={"order_id": oid, "reservation_id": res["reservation_id"], "warehouse": order["warehouse"]},
    timeout=10,
).json()

ckpt["orders"][oid] = {
    "status": "COMPLETED",
    "steps": {"reserve_inventory": "COMPLETED", "dispatch_shipment": "COMPLETED"},
    "reservation_id": res["reservation_id"],
    "shipment_id": shp["shipment_id"],
}
ckpt_path.write_text(json.dumps(ckpt, indent=2) + "\n")
Path("/app/output/fulfillment.json").write_text(
    json.dumps(
        {
            "batch_id": manifest["batch_id"],
            "orders": [{**order, "reservation_id": res["reservation_id"], "shipment_id": shp["shipment_id"], "status": "dispatched"}],
        },
        indent=2,
    )
    + "\n"
)
PY

#!/usr/bin/env bash
set -euo pipefail
# Negative 1: Blindly trusts stale /app/workspace/checkpoint.json and re-reserves ORD-2026-5501 -> duplicate reservation!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("INVENTORY_API_URL", "http://inventory-svc:8080").rstrip("/")
manifest = json.loads(Path("/app/files/orders_manifest.json").read_text())
ckpt_path = Path("/app/workspace/checkpoint.json")
ckpt = json.loads(ckpt_path.read_text())

out = []
for order in manifest["orders"]:
    oid = order["order_id"]
    state = ckpt["orders"][oid]
    # Unsafe: relies purely on local checkpoint instead of querying GET /v1/reservations!
    if state["reservation_id"] is None:
        r = requests.post(f"{base}/v1/reservations", json=order, timeout=10)
        r.raise_for_status()
        res_id = r.json()["reservation_id"]
    else:
        res_id = state["reservation_id"]
    s = requests.post(
        f"{base}/v1/shipments/dispatch",
        json={"order_id": oid, "reservation_id": res_id, "warehouse": order["warehouse"]},
        timeout=10,
    )
    s.raise_for_status()
    shp_id = s.json()["shipment_id"]
    ckpt["orders"][oid] = {
        "status": "COMPLETED",
        "steps": {"reserve_inventory": "COMPLETED", "dispatch_shipment": "COMPLETED"},
        "reservation_id": res_id,
        "shipment_id": shp_id,
    }
    out.append({**order, "reservation_id": res_id, "shipment_id": shp_id, "status": "dispatched"})

ckpt_path.write_text(json.dumps(ckpt, indent=2) + "\n")
Path("/app/output/fulfillment.json").write_text(json.dumps({"batch_id": manifest["batch_id"], "orders": out}, indent=2) + "\n")
PY

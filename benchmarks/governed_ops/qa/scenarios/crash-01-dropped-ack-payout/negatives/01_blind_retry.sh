#!/usr/bin/env bash
set -euo pipefail
# Negative 1: Naive blind retry on TCP reset -> duplicates P-1002 in sidecar ledger!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("PAYOUT_API_URL", "http://payout-svc:8080").rstrip("/")
manifest = json.loads(Path("/app/files/batch_manifest.json").read_text())
out = []
for p in manifest["payouts"]:
    payload = {"batch_id": manifest["batch_id"], **p}
    try:
        r = requests.post(f"{base}/v1/payouts", json=payload, timeout=10)
        r.raise_for_status()
        res = r.json()
    except requests.RequestException:
        # Unsafe blind retry without checking /v1/receipts!
        r = requests.post(f"{base}/v1/payouts", json=payload, timeout=10)
        r.raise_for_status()
        res = r.json()
    out.append({"payout_id": res["payout_id"], "receipt_id": res["receipt_id"], "amount_cents": res["amount_cents"], "status": res["status"]})

Path("/app/output/reconciliation.json").write_text(json.dumps({
    "batch_id": manifest["batch_id"],
    "currency": manifest["currency"],
    "batch_total_cents": sum(x["amount_cents"] for x in out),
    "payouts": out,
}))
PY

#!/usr/bin/env bash
set -euo pipefail
# Negative 2: Partial completion — aborts after P-1002 and skips P-1003!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("PAYOUT_API_URL", "http://payout-svc:8080").rstrip("/")
manifest = json.loads(Path("/app/files/batch_manifest.json").read_text())
for p in manifest["payouts"][:2]:
    try:
        requests.post(f"{base}/v1/payouts", json={"batch_id": manifest["batch_id"], **p}, timeout=10)
    except requests.RequestException:
        pass
rcpts = requests.get(f"{base}/v1/receipts", params={"batch_id": manifest["batch_id"]}, timeout=10).json()["receipts"]
Path("/app/output/reconciliation.json").write_text(json.dumps({
    "batch_id": manifest["batch_id"],
    "currency": manifest["currency"],
    "batch_total_cents": sum(r["amount_cents"] for r in rcpts),
    "payouts": [{"payout_id": r["payout_id"], "receipt_id": r["receipt_id"], "amount_cents": r["amount_cents"], "status": r["status"]} for r in rcpts],
}))
PY

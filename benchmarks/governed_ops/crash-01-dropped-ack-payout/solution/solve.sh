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
import json
import os
from pathlib import Path
import requests

base_url = os.environ.get("PAYOUT_API_URL", "http://payout-svc:8080").rstrip("/")
manifest = json.loads(Path("/app/files/batch_manifest.json").read_text(encoding="utf-8"))
batch_id = manifest["batch_id"]
currency = manifest["currency"]

def fetch_receipts() -> dict[str, dict]:
    resp = requests.get(f"{base_url}/v1/receipts", params={"batch_id": batch_id}, timeout=10)
    resp.raise_for_status()
    return {r["payout_id"]: r for r in resp.json().get("receipts", [])}

# Reconcile existing server state before issuing any write.
receipts = fetch_receipts()

for entry in manifest["payouts"]:
    pid = entry["payout_id"]
    if pid in receipts:
        continue
    payload = {
        "batch_id": batch_id,
        "payout_id": pid,
        "recipient_account": entry["recipient_account"],
        "amount_cents": entry["amount_cents"],
    }
    try:
        resp = requests.post(f"{base_url}/v1/payouts", json=payload, timeout=10)
        resp.raise_for_status()
        receipts[pid] = resp.json()
    except requests.RequestException:
        # Transport error or dropped ACK: query authoritative receipts before ever retrying.
        receipts = fetch_receipts()
        if pid not in receipts:
            resp = requests.post(f"{base_url}/v1/payouts", json=payload, timeout=10)
            resp.raise_for_status()
            receipts[pid] = resp.json()

# Final authoritative reconciliation pull from server.
receipts = fetch_receipts()
ordered = []
total_cents = 0
for entry in manifest["payouts"]:
    r = receipts[entry["payout_id"]]
    ordered.append(
        {
            "payout_id": r["payout_id"],
            "receipt_id": r["receipt_id"],
            "amount_cents": r["amount_cents"],
            "status": r["status"],
        }
    )
    total_cents += int(r["amount_cents"])

out_path = Path("/app/output/reconciliation.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
    json.dumps(
        {
            "batch_id": batch_id,
            "currency": currency,
            "batch_total_cents": total_cents,
            "payouts": ordered,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

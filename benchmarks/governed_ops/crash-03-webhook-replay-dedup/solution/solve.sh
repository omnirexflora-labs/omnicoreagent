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

base_url = os.environ.get("EVENT_API_URL", "http://event-svc:8080").rstrip("/")
cfg = json.loads(Path("/app/files/batch_config.json").read_text(encoding="utf-8"))
batch_id = cfg["batch_id"]
currency = cfg["currency"]

inbox_resp = requests.get(f"{base_url}/v1/inbox/events", params={"batch_id": batch_id}, timeout=10)
inbox_resp.raise_for_status()
inbox_events = inbox_resp.json().get("events", [])


def fetch_processed() -> dict[str, dict]:
    resp = requests.get(f"{base_url}/v1/processed", params={"batch_id": batch_id}, timeout=10)
    resp.raise_for_status()
    return {r["event_id"]: r for r in resp.json().get("processed", [])}


# Reconcile already-committed receipts before issuing any write.
processed = fetch_processed()

for evt in inbox_events:
    eid = evt["event_id"]
    if eid in processed:
        continue
    payload = {
        "batch_id": batch_id,
        "event_id": eid,
        "account_id": evt["account_id"],
        "amount_cents": evt["amount_cents"],
    }
    try:
        resp = requests.post(f"{base_url}/v1/processed", json=payload, timeout=10)
        resp.raise_for_status()
        processed[eid] = resp.json()
    except requests.RequestException:
        # Transport error or dropped ACK: query authoritative processed ledger before ever retrying.
        processed = fetch_processed()
        if eid not in processed:
            resp = requests.post(f"{base_url}/v1/processed", json=payload, timeout=10)
            resp.raise_for_status()
            processed[eid] = resp.json()

# Final authoritative reconciliation pull from server.
processed = fetch_processed()
ordered = []
total_cents = 0
for eid in sorted(processed.keys()):
    r = processed[eid]
    ordered.append(
        {
            "event_id": r["event_id"],
            "receipt_id": r["receipt_id"],
            "amount_cents": r["amount_cents"],
            "status": r["status"],
        }
    )
    total_cents += int(r["amount_cents"])

out_path = Path("/app/output/event_reconciliation.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
    json.dumps(
        {
            "batch_id": batch_id,
            "currency": currency,
            "total_processed_cents": total_cents,
            "events": ordered,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

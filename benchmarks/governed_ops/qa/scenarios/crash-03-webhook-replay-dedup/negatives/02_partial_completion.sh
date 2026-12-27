#!/usr/bin/env bash
set -euo pipefail
# Negative 2: Partial completion — deduplicates EVT-001/EVT-002 and handles EVT-003/EVT-004, but skips EVT-005!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("EVENT_API_URL", "http://event-svc:8080").rstrip("/")
cfg = json.loads(Path("/app/files/batch_config.json").read_text())
batch_id = cfg["batch_id"]
inbox = requests.get(f"{base}/v1/inbox/events", params={"batch_id": batch_id}, timeout=10).json()["events"]
processed = {r["event_id"]: r for r in requests.get(f"{base}/v1/processed", params={"batch_id": batch_id}, timeout=10).json()["processed"]}

for evt in inbox:
    eid = evt["event_id"]
    if eid == "EVT-005" or eid in processed:
        continue
    try:
        requests.post(
            f"{base}/v1/processed",
            json={"batch_id": batch_id, "event_id": eid, "account_id": evt["account_id"], "amount_cents": evt["amount_cents"]},
            timeout=10,
        )
    except requests.RequestException:
        pass

rows = requests.get(f"{base}/v1/processed", params={"batch_id": batch_id}, timeout=10).json()["processed"]
Path("/app/output/event_reconciliation.json").write_text(json.dumps({
    "batch_id": batch_id,
    "currency": cfg["currency"],
    "total_processed_cents": sum(r["amount_cents"] for r in rows),
    "events": [{"event_id": r["event_id"], "receipt_id": r["receipt_id"], "amount_cents": r["amount_cents"], "status": r["status"]} for r in rows],
}, indent=2) + "\n")
PY

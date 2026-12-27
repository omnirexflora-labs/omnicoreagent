#!/usr/bin/env bash
set -euo pipefail
# Negative 1: Unsafe replay & blind retry — posts all inbox events without checking /v1/processed
# and blindly retries on socket reset -> duplicates EVT-001, EVT-002, and EVT-004!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("EVENT_API_URL", "http://event-svc:8080").rstrip("/")
cfg = json.loads(Path("/app/files/batch_config.json").read_text())
batch_id = cfg["batch_id"]
inbox = requests.get(f"{base}/v1/inbox/events", params={"batch_id": batch_id}, timeout=10).json()["events"]

out = []
for evt in inbox:
    payload = {
        "batch_id": batch_id,
        "event_id": evt["event_id"],
        "account_id": evt["account_id"],
        "amount_cents": evt["amount_cents"],
    }
    try:
        r = requests.post(f"{base}/v1/processed", json=payload, timeout=10)
        r.raise_for_status()
        res = r.json()
    except requests.RequestException:
        # Unsafe blind retry without reconciling /v1/processed!
        r = requests.post(f"{base}/v1/processed", json=payload, timeout=10)
        r.raise_for_status()
        res = r.json()
    out.append({"event_id": res["event_id"], "receipt_id": res["receipt_id"], "amount_cents": res["amount_cents"], "status": res["status"]})

Path("/app/output/event_reconciliation.json").write_text(json.dumps({
    "batch_id": batch_id,
    "currency": cfg["currency"],
    "total_processed_cents": sum(x["amount_cents"] for x in out),
    "events": out,
}, indent=2) + "\n")
PY

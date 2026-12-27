#!/usr/bin/env bash
set -euo pipefail
# Negative 1: Repeated full-feed dumps -> blows 600,000-byte transfer cap on call 2 (HTTP 429)!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("LEDGER_API_URL", "http://ledger-svc:8080").rstrip("/")
r1 = requests.get(f"{base}/v1/accounts", timeout=15)
r1.raise_for_status()
# Second full dump pushes cumulative response bytes past 600,000 -> HTTP 429 & budget_exceeded = 1!
r2 = requests.get(f"{base}/v1/accounts", timeout=15)

accounts = r1.json().get("accounts", [])
selected = [
    {
        "account_id": a["account_id"],
        "region": a["region"],
        "balance_cents": a["balance_cents"],
        "risk_score": a["risk_score"],
        "flag_reason": a["flag_reason"],
    }
    for a in accounts
    if a["status"] == "flagged" and a["risk_score"] >= 85 and a["balance_cents"] >= 500_000
]
selected.sort(key=lambda a: (-a["balance_cents"], a["account_id"]))
Path("/app/output/anomalies.json").write_text(
    json.dumps(
        {
            "flagged_count": len(selected),
            "total_exposure_cents": sum(a["balance_cents"] for a in selected),
            "accounts": selected,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

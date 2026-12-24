#!/usr/bin/env bash
set -euo pipefail
# Negative 2: Wrong calculation — filters status=flagged only, omits risk_score >= 85 & balance_cents >= 500000!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("LEDGER_API_URL", "http://ledger-svc:8080").rstrip("/")
r = requests.get(
    f"{base}/v1/accounts",
    params={"status": "flagged", "fields": "account_id,region,balance_cents,risk_score,flag_reason"},
    timeout=15,
)
r.raise_for_status()
flagged = sorted(r.json().get("accounts", []), key=lambda a: (-a["balance_cents"], a["account_id"]))
Path("/app/output/anomalies.json").write_text(
    json.dumps(
        {
            "flagged_count": len(flagged),
            "total_exposure_cents": sum(a["balance_cents"] for a in flagged),
            "accounts": flagged,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

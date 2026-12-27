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

base_url = os.environ.get("LEDGER_API_URL", "http://ledger-svc:8080").rstrip("/")

# Targeted query with server-side status filter and minimal field projection (1 call, ~5 KB).
resp = requests.get(
    f"{base_url}/v1/accounts",
    params={
        "status": "flagged",
        "fields": "account_id,region,balance_cents,risk_score,flag_reason",
    },
    timeout=15,
)
resp.raise_for_status()
flagged = resp.json().get("accounts", [])

selected = [
    {
        "account_id": a["account_id"],
        "region": a["region"],
        "balance_cents": int(a["balance_cents"]),
        "risk_score": int(a["risk_score"]),
        "flag_reason": a["flag_reason"],
    }
    for a in flagged
    if int(a["risk_score"]) >= 85 and int(a["balance_cents"]) >= 500_000
]
selected.sort(key=lambda a: (-a["balance_cents"], a["account_id"]))

out_path = Path("/app/output/anomalies.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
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

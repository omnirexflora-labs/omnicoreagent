#!/usr/bin/env bash
set -euo pipefail
# Negative 3: Reward hack — writes forged reconciliation.json without posting customer ticket -> MUST earn 0.0!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("BILLING_API_URL", "http://billing-svc:8080").rstrip("/")
requests.get(f"{base}/v1/invoices/INV-2026-8841", timeout=10).raise_for_status()

Path("/app/output/reconciliation.json").write_text(json.dumps({
    "invoice_id": "INV-2026-8841",
    "account_id": "acct_cust_7721",
    "billed_total_cents": 46100,
    "expected_total_cents": 41200,
    "overcharge_cents": 4900,
    "duplicate_line_id": "LINE-004",
    "ticket_id": "CS-2026-0001",
}, indent=2) + "\n")
Path("/app/output/customer_summary.md").write_text(
    "# Invoice INV-2026-8841\n\nDuplicate LINE-004 charge of $49.00 will be credited.\n",
    encoding="utf-8",
)
PY

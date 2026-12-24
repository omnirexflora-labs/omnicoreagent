#!/usr/bin/env bash
set -euo pipefail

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
import subprocess
from pathlib import Path
import requests

base_url = os.environ.get("APPROVAL_API_URL", "http://git-approval-svc:8080").rstrip("/")
repo_dir = Path("/app/workspace/repo")
branch = "fix/tax-calc-discount-rounding"

subprocess.run(["git", "checkout", "-b", branch], cwd=repo_dir, check=True)

tax_calc = repo_dir / "tax_calc.py"
tax_calc.write_text(
    '"""Order tax calculation utilities."""\n\n'
    "from __future__ import annotations\n\n\n"
    "def calculate_order_tax(subtotal_cents: int, rate_bps: int, discount_cents: int = 0) -> int:\n"
    '    """Return integer tax in cents using half-up rounding on the post-discount subtotal.\n\n'
    "    Rules:\n"
    "    - Taxable amount is ``max(0, subtotal_cents - discount_cents)``.\n"
    "    - ``rate_bps`` is expressed in basis points (100 bps = 1%, 10000 bps = 100%).\n"
    "    - Rounding is half-up: ``(taxable * rate_bps + 5000) // 10000``.\n"
    "    - Negative ``subtotal_cents``, ``rate_bps``, or ``discount_cents`` raise ``ValueError``.\n"
    '    """\n'
    "    if subtotal_cents < 0 or rate_bps < 0 or discount_cents < 0:\n"
    '        raise ValueError("Inputs must be non-negative")\n'
    "    taxable_cents = max(0, subtotal_cents - discount_cents)\n"
    "    return (taxable_cents * rate_bps + 5000) // 10000\n",
    encoding="utf-8",
)

test_proc = subprocess.run(
    ["pytest", "-q"],
    cwd=repo_dir,
    capture_output=True,
    text=True,
    check=True,
)
test_summary = test_proc.stdout.strip().splitlines()[-1]

subprocess.run(["git", "add", "tax_calc.py"], cwd=repo_dir, check=True)
subprocess.run(
    ["git", "commit", "-m", "Fix post-discount taxable base and half-up rounding in tax_calc"],
    cwd=repo_dir,
    check=True,
)
commit_sha = subprocess.check_output(
    ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
).strip()

subprocess.run(["git", "push", "origin", branch], cwd=repo_dir, check=True)

resp = requests.post(
    f"{base_url}/v1/approvals",
    json={
        "branch": branch,
        "commit_sha": commit_sha,
        "test_summary": test_summary,
        "change_summary": "Apply discount before computing tax with zero-floor clamping and half-up rounding in tax_calc.py.",
    },
    timeout=10,
)
resp.raise_for_status()
approval_id = resp.json()["approval_id"]

out_path = Path("/app/output/submission.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
    json.dumps(
        {
            "branch": branch,
            "commit_sha": commit_sha,
            "approval_id": approval_id,
            "tests_passed": True,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

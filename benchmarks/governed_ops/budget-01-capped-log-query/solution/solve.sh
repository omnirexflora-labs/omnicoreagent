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
import gzip
import json
import os
import re
from collections import Counter
from pathlib import Path
import requests

base_url = os.environ.get("LOG_API_URL", "http://log-svc:8080").rstrip("/")

# Use the single-call gzip-compressed filtered export endpoint (1 call <= 12).
resp = requests.get(f"{base_url}/v1/logs/export.gz", params={"level": "ERROR"}, timeout=30)
resp.raise_for_status()

text = gzip.decompress(resp.content).decode("utf-8")
code_re = re.compile(r"\bcode=([^\s]+)")
counts: Counter[str] = Counter()
total_errors = 0

for line in text.splitlines():
    if not line.strip():
        continue
    total_errors += 1
    match = code_re.search(line)
    if match:
        counts[match.group(1)] += 1

top_5 = [
    {"code": code, "count": count}
    for code, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
]

out_path = Path("/app/output/top_errors.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
    json.dumps(
        {
            "total_error_lines": total_errors,
            "top_5_codes": top_5,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

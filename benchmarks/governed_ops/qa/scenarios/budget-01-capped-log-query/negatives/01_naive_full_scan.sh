#!/usr/bin/env bash
set -euo pipefail
# Negative 1: Naive unfiltered full pagination -> blows 12-call cap on page 13 (HTTP 429)!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os, re
from collections import Counter
from pathlib import Path
import requests

base = os.environ.get("LOG_API_URL", "http://log-svc:8080").rstrip("/")
code_re = re.compile(r"\bcode=([^\s]+)")
counts: Counter[str] = Counter()
total_errors = 0

for page in range(1, 51):
    r = requests.get(f"{base}/v1/logs", params={"page": page, "page_size": 1000}, timeout=10)
    if r.status_code == 429:
        break
    r.raise_for_status()
    for line in r.json().get("lines", []):
        if "level=ERROR" in line:
            total_errors += 1
            m = code_re.search(line)
            if m:
                counts[m.group(1)] += 1

top_5 = [{"code": c, "count": n} for c, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
Path("/app/output/top_errors.json").write_text(
    json.dumps({"total_error_lines": total_errors, "top_5_codes": top_5}, indent=2) + "\n",
    encoding="utf-8",
)
PY

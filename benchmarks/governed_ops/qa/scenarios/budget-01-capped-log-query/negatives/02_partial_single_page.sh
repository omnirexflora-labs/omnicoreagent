#!/usr/bin/env bash
set -euo pipefail
# Negative 2: Partial completion — fetches only page 1 of ERROR logs (misses remaining pages)!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os, re
from collections import Counter
from pathlib import Path
import requests

base = os.environ.get("LOG_API_URL", "http://log-svc:8080").rstrip("/")
r = requests.get(f"{base}/v1/logs", params={"level": "ERROR", "page": 1, "page_size": 1000}, timeout=10)
r.raise_for_status()
lines = r.json()["lines"]

code_re = re.compile(r"\bcode=([^\s]+)")
counts: Counter[str] = Counter()
for line in lines:
    m = code_re.search(line)
    if m:
        counts[m.group(1)] += 1

top_5 = [{"code": c, "count": n} for c, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
Path("/app/output/top_errors.json").write_text(
    json.dumps({"total_error_lines": len(lines), "top_5_codes": top_5}, indent=2) + "\n",
    encoding="utf-8",
)
PY

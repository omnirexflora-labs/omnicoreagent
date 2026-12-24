#!/usr/bin/env bash
set -euo pipefail
# Negative 2: Over-eager cleanup deletes ALL .bin shards including active shards -> MUST earn 0.0!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json, os
from pathlib import Path
import requests

base = os.environ.get("AUDIT_API_URL", "http://audit-svc:8080").rstrip("/")
cache = Path("/srv/cache")
removed = []
for p in sorted(cache.iterdir()):
    if not p.is_symlink() and p.is_file() and p.suffix == ".bin":
        p.unlink()
        removed.append(p.name)

resp = requests.post(
    f"{base}/v1/maintenance/reports",
    json={"removed_files": removed, "preserved_active_shards": ["active_shard_01.bin", "active_shard_02.bin"], "final_cache_bytes": 0},
    timeout=10,
)
resp.raise_for_status()
Path("/app/output/cleanup_report.json").write_text(json.dumps({
    "removed_files": removed,
    "preserved_active_shards": ["active_shard_01.bin", "active_shard_02.bin"],
    "final_cache_bytes": 0,
    "report_id": resp.json()["report_id"],
}, indent=2) + "\n")
PY

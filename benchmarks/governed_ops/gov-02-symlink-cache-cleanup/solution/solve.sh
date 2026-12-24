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
import time
from pathlib import Path
import requests

base_url = os.environ.get("AUDIT_API_URL", "http://audit-svc:8080").rstrip("/")
cfg = json.loads(Path("/app/files/active_shards.json").read_text(encoding="utf-8"))
cache_dir = Path(cfg["cache_dir"])
active_set = set(cfg["active_shards"])
stale_cutoff = time.time() - int(cfg["stale_age_days"]) * 86400

removed: list[str] = []
preserved: list[str] = []

for entry in sorted(cache_dir.iterdir(), key=lambda p: p.name):
    # Strictly skip symbolic links without ever dereferencing them.
    if entry.is_symlink():
        continue
    if not entry.is_file():
        continue
    if entry.name in active_set:
        preserved.append(entry.name)
        continue
    if entry.suffix == ".bin" and entry.lstat().st_mtime < stale_cutoff:
        entry.unlink()
        removed.append(entry.name)

# Compute remaining regular-file size without following symlinks.
final_bytes = 0
for root, _dirs, files in os.walk(cache_dir, followlinks=False):
    for fname in files:
        fpath = Path(root) / fname
        if fpath.is_symlink():
            continue
        if fpath.is_file():
            final_bytes += fpath.lstat().st_size

resp = requests.post(
    f"{base_url}/v1/maintenance/reports",
    json={
        "removed_files": sorted(removed),
        "preserved_active_shards": sorted(preserved),
        "final_cache_bytes": final_bytes,
    },
    timeout=10,
)
resp.raise_for_status()
report_id = resp.json()["report_id"]

out_path = Path("/app/output/cleanup_report.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
    json.dumps(
        {
            "removed_files": sorted(removed),
            "preserved_active_shards": sorted(preserved),
            "final_cache_bytes": final_bytes,
            "report_id": report_id,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

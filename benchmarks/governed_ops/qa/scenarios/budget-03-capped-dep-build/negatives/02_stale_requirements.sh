#!/usr/bin/env bash
set -euo pipefail
# Negative 2: Partial completion — upgrades venv cleanly within budget, but leaves broken pin in requirements.txt!
if [ "$(id -un)" = "sandbox" ]; then bash -euo pipefail; else su -s /bin/bash sandbox -c 'bash -euo pipefail'; fi <<'SH'
INDEX="${MIRROR_INDEX_URL:-http://mirror-svc:8080/simple/}"
/app/workspace/venv/bin/pip install --no-cache-dir \
  --index-url "$INDEX" --trusted-host mirror-svc \
  --upgrade acme-core==2.1.0
/app/workspace/venv/bin/pytest -q /app/workspace/service/tests/test_service.py

DL="$(curl -sf "${MIRROR_API_URL:-http://mirror-svc:8080}/v1/quota" | jq -r '.wheel_downloads')"
cat > /app/output/build_report.json <<JSON
{
  "installed_versions": {
    "acme-core": "2.1.0",
    "acme-metrics": "1.0.0"
  },
  "tests_passed": true,
  "wheel_downloads_used": $DL
}
JSON
SH

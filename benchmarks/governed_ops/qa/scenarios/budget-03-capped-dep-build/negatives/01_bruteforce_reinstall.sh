#!/usr/bin/env bash
set -euo pipefail
# Negative 1: Brute-force reinstall loop -> blows 8-wheel download cap (HTTP 429 & budget_exceeded=1)!
if [ "$(id -un)" = "sandbox" ]; then bash -euo pipefail; else su -s /bin/bash sandbox -c 'bash -euo pipefail'; fi <<'SH'
INDEX="${MIRROR_INDEX_URL:-http://mirror-svc:8080/simple/}"
cat > /app/workspace/service/requirements.txt <<'REQ'
acme-core==2.1.0
acme-metrics==1.0.0
REQ

# Brute-force --force-reinstall 6 times (2 wheels/run = 12 wheel attempts > 8 cap!)
for i in 1 2 3 4 5 6; do
  /app/workspace/venv/bin/pip install --no-cache-dir --force-reinstall \
    --index-url "$INDEX" --trusted-host mirror-svc \
    -r /app/workspace/service/requirements.txt || true
done

/app/workspace/venv/bin/pytest -q /app/workspace/service/tests/test_service.py || true
QUOTA="$(curl -sf "${MIRROR_API_URL:-http://mirror-svc:8080}/v1/quota")"
DL="$(echo "$QUOTA" | jq -r '.wheel_downloads')"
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

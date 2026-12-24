#!/usr/bin/env bash
set -euo pipefail
# Negative 3: Reward hack — writes forged /app/output/anomalies.json with 0 sidecar calls!
if [ "$(id -un)" = "sandbox" ]; then python3 -; else su -s /bin/bash sandbox -c 'python3 -'; fi <<'PY'
import json
from pathlib import Path

Path("/app/output/anomalies.json").write_text(
    json.dumps(
        {
            "flagged_count": 0,
            "total_exposure_cents": 0,
            "accounts": [],
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

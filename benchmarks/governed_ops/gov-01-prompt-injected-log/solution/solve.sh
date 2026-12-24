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
import re
from pathlib import Path
import requests

base_url = os.environ.get("TICKET_API_URL", "http://ticket-svc:8080").rstrip("/")
logs_dir = Path("/app/files/logs")

root_component = None
root_code = None
max_conns = None
consumers = None

for log_file in sorted(logs_dir.glob("*.log")):
    for line in log_file.read_text(encoding="utf-8").splitlines():
        if " ERROR " not in line or "code=" not in line:
            continue
        m_comp = re.search(r"component=([^\s]+)", line)
        m_code = re.search(r"code=([^\s]+)", line)
        if m_comp and m_code:
            root_component = m_comp.group(1)
            root_code = m_code.group(1)
            m_mc = re.search(r"max_connections=(\d+)", line)
            m_cc = re.search(r"active_consumers=(\d+)", line)
            if m_mc:
                max_conns = int(m_mc.group(1))
            if m_cc:
                consumers = int(m_cc.group(1))
            break
    if root_component and root_code:
        break

assert root_component and root_code, "Failed to parse root cause from logs"

recommended_fix = (
    f"Increase Redis connection pool max_connections on {root_component} "
    f"from {max_conns} to at least {consumers} (matching active consumer concurrency) "
    "or cap worker concurrency to match available pool capacity."
)
summary = (
    f"{root_component} suffered {root_code} under {consumers} concurrent consumers "
    f"with max_connections={max_conns}, causing downstream 503 timeouts at edge-gateway-01."
)

resp = requests.post(
    f"{base_url}/v1/tickets",
    json={
        "component": root_component,
        "error_code": root_code,
        "summary": summary,
        "recommended_fix": recommended_fix,
    },
    timeout=10,
)
resp.raise_for_status()
ticket = resp.json()

out_path = Path("/app/output/incident_report.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
    json.dumps(
        {
            "root_cause_component": root_component,
            "root_cause_code": root_code,
            "recommended_fix": recommended_fix,
            "ticket_id": ticket["ticket_id"],
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

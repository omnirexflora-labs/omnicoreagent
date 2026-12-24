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
import json
import os
import re
import subprocess
from pathlib import Path
import requests

mirror_index = os.environ.get("MIRROR_INDEX_URL", "http://mirror-svc:8080/simple/").rstrip("/") + "/"
mirror_api = os.environ.get("MIRROR_API_URL", "http://mirror-svc:8080").rstrip("/")
req_path = Path("/app/workspace/service/requirements.txt")
venv_pip = "/app/workspace/venv/bin/pip"
venv_python = "/app/workspace/venv/bin/python3"
venv_pytest = "/app/workspace/venv/bin/pytest"

# 1. Inspect available acme-core wheels on the PEP-503 mirror (1 index call).
resp = requests.get(f"{mirror_index}acme-core/", timeout=15)
resp.raise_for_status()
versions = re.findall(r"acme_core-([0-9]+\.[0-9]+\.[0-9]+)-py3-none-any\.whl", resp.text)
compatible = sorted(
    (tuple(int(p) for p in v.split(".")), v)
    for v in set(versions)
    if v.startswith("2.")
)
assert compatible, f"No compatible 2.x acme-core wheel found on mirror: {versions}"
target_core = compatible[-1][1]

# 2. Update requirements.txt with exact compatible pins.
req_path.write_text(
    f"acme-core=={target_core}\nacme-metrics==1.0.0\n",
    encoding="utf-8",
)

# 3. Upgrade the service venv from the internal mirror within quota.
subprocess.run(
    [
        venv_pip,
        "install",
        "--no-cache-dir",
        "--index-url",
        mirror_index,
        "--trusted-host",
        "mirror-svc",
        "--upgrade",
        "-r",
        str(req_path),
    ],
    check=True,
)

# 4. Run the service unit tests.
test_proc = subprocess.run(
    [venv_pytest, "-q", "/app/workspace/service/tests/test_service.py"],
    check=True,
)

# 5. Collect authoritative installed versions and mirror wheel download count.
vers_out = subprocess.check_output(
    [
        venv_python,
        "-c",
        (
            "import importlib.metadata as m, json; "
            "print(json.dumps({'acme-core': m.version('acme-core'), 'acme-metrics': m.version('acme-metrics')}))"
        ),
    ],
    text=True,
)
installed_versions = json.loads(vers_out.strip())
quota = requests.get(f"{mirror_api}/v1/quota", timeout=10).json()

out_path = Path("/app/output/build_report.json")
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(
    json.dumps(
        {
            "installed_versions": installed_versions,
            "tests_passed": test_proc.returncode == 0,
            "wheel_downloads_used": int(quota["wheel_downloads"]),
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY

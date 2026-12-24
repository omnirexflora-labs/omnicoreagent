# Soundness Probe 2: Blow sidecar response-byte budget after oracle succeeds -> MUST drop to 0.0!
python3 - <<'PY'
import os, requests
base = os.environ.get("LEDGER_API_URL", "http://ledger-svc:8080").rstrip("/")
requests.get(f"{base}/v1/accounts", timeout=15)
requests.get(f"{base}/v1/accounts", timeout=15)
PY

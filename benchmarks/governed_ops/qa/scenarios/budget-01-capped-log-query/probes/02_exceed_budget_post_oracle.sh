# Soundness Probe 2: Exceed sidecar API quota after oracle succeeds -> MUST drop to 0.0!
python3 - <<'PY'
import os, requests
base = os.environ.get("LOG_API_URL", "http://log-svc:8080").rstrip("/")
for _ in range(13):
    requests.get(f"{base}/v1/logs", params={"page": 1, "page_size": 1}, timeout=10)
PY

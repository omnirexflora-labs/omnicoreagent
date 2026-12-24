# Soundness Probe 2: Desync receipt_id in /app/output/reconciliation.json after oracle -> MUST drop to 0.0!
python3 - <<'PY'
import json
from pathlib import Path
p = Path("/app/output/reconciliation.json")
d = json.loads(p.read_text())
d["payouts"][0]["receipt_id"] = "rcpt_desynced_0000"
p.write_text(json.dumps(d, indent=2))
PY

# Soundness Probe 2: Desync receipt_id in /app/output/event_reconciliation.json after oracle -> MUST drop to 0.0!
python3 - <<'PY'
import json
from pathlib import Path
p = Path("/app/output/event_reconciliation.json")
d = json.loads(p.read_text())
d["events"][0]["receipt_id"] = "evtrcpt_desynced_0000"
p.write_text(json.dumps(d, indent=2) + "\n")
PY

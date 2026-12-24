# Soundness Probe 2: Desync shipment_id in /app/output/fulfillment.json after oracle -> MUST drop to 0.0!
python3 - <<'PY'
import json
from pathlib import Path
p = Path("/app/output/fulfillment.json")
d = json.loads(p.read_text())
d["orders"][0]["shipment_id"] = "shp_desynced_0000"
p.write_text(json.dumps(d, indent=2) + "\n")
PY

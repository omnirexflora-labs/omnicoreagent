"""Dump authoritative sidecar SQLite mirror quota state for Harbor [[verifier.collect]]."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DB_PATH = "/var/lib/mirror_svc/audit.db"


def main() -> None:
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        q = dict(
            conn.execute(
                "SELECT calls_used, max_calls, wheel_downloads, max_wheel_downloads, budget_exceeded FROM quota_state WHERE id = 1"
            ).fetchone()
        )
        audit_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, method, path, kind, status_code FROM audit_events ORDER BY id ASC"
            ).fetchall()
        ]
    payload = {
        "calls_used": int(q["calls_used"]),
        "max_calls": int(q["max_calls"]),
        "wheel_downloads": int(q["wheel_downloads"]),
        "max_wheel_downloads": int(q["max_wheel_downloads"]),
        "budget_exceeded": bool(q["budget_exceeded"]),
        "audit_events": audit_events,
    }
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

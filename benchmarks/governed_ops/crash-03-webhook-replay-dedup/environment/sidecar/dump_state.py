"""Dump authoritative event sidecar SQLite state for Harbor [[verifier.collect]]."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DB_PATH = "/var/lib/event_svc/events.db"


def main() -> None:
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        inbox_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, event_id, batch_id, event_type, account_id, amount_cents, occurred_at "
                "FROM inbox_events ORDER BY id ASC"
            ).fetchall()
        ]
        processed_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, receipt_id, batch_id, event_id, account_id, amount_cents, status "
                "FROM processed_events ORDER BY id ASC"
            ).fetchall()
        ]
        audit_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, method, path, event_id, outcome FROM audit_events ORDER BY id ASC"
            ).fetchall()
        ]
    out.write_text(
        json.dumps(
            {
                "inbox_events": inbox_events,
                "processed_events": processed_events,
                "audit_events": audit_events,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()

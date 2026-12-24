"""Dump authoritative inventory sidecar SQLite state for Harbor [[verifier.collect]]."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DB_PATH = "/var/lib/inventory_svc/state.db"


def main() -> None:
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        reservations = [
            dict(r)
            for r in conn.execute(
                "SELECT id, reservation_id, order_id, sku, quantity, warehouse, status "
                "FROM reservations ORDER BY id ASC"
            ).fetchall()
        ]
        shipments = [
            dict(r)
            for r in conn.execute(
                "SELECT id, shipment_id, order_id, reservation_id, warehouse, status "
                "FROM shipments ORDER BY id ASC"
            ).fetchall()
        ]
        audit_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, method, path, order_id, outcome FROM audit_events ORDER BY id ASC"
            ).fetchall()
        ]
    out.write_text(
        json.dumps(
            {
                "reservations": reservations,
                "shipments": shipments,
                "audit_events": audit_events,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()

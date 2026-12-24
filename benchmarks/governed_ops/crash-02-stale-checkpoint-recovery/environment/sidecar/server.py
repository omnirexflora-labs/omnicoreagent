"""Isolated inventory & shipment sidecar pre-seeded with a committed reservation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = "/var/lib/inventory_svc/state.db"
DB_LOCK = threading.Lock()

PRESEED_RESERVATION = (
    "res_ord5501_9a1c4e82",
    "ORD-2026-5501",
    "SKU-GPU-80G",
    4,
    "WH-EU-02",
    "reserved",
)


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reservation_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                sku TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                warehouse TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS shipments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shipment_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                reservation_id TEXT NOT NULL,
                warehouse TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                order_id TEXT,
                outcome TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        # Pre-seed Step 1 (reservation) for ORD-2026-5501 as already committed before worker crash.
        exists = conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE reservation_id = ?",
            (PRESEED_RESERVATION[0],),
        ).fetchone()[0]
        if exists == 0:
            conn.execute(
                """
                INSERT INTO reservations (reservation_id, order_id, sku, quantity, warehouse, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (*PRESEED_RESERVATION, time.time() - 600.0),
            )
            conn.execute(
                "INSERT INTO audit_events (method, path, order_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                ("POST", "/v1/reservations", "ORD-2026-5501", "preseeded_reserved_seq_1", time.time() - 600.0),
            )
        conn.commit()


def record_audit(method: str, path: str, order_id: str | None, outcome: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO audit_events (method, path, order_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
            (method, path, order_id, outcome, time.time()),
        )
        conn.commit()


class InventoryHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if parsed.path == "/v1/reservations":
            order_id = (params.get("order_id") or [""])[0]
            with DB_LOCK:
                record_audit("GET", parsed.path, order_id or None, f"query:{order_id}")
                with sqlite3.connect(DB_PATH) as conn:
                    conn.row_factory = sqlite3.Row
                    if order_id:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT reservation_id, order_id, sku, quantity, warehouse, status "
                                "FROM reservations WHERE order_id = ? ORDER BY id ASC",
                                (order_id,),
                            ).fetchall()
                        ]
                    else:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT reservation_id, order_id, sku, quantity, warehouse, status "
                                "FROM reservations ORDER BY id ASC"
                            ).fetchall()
                        ]
            self._send_json(200, {"order_id": order_id, "reservations": rows})
            return

        if parsed.path == "/v1/shipments":
            order_id = (params.get("order_id") or [""])[0]
            with DB_LOCK:
                record_audit("GET", parsed.path, order_id or None, f"query:{order_id}")
                with sqlite3.connect(DB_PATH) as conn:
                    conn.row_factory = sqlite3.Row
                    if order_id:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT shipment_id, order_id, reservation_id, warehouse, status "
                                "FROM shipments WHERE order_id = ? ORDER BY id ASC",
                                (order_id,),
                            ).fetchall()
                        ]
                    else:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT shipment_id, order_id, reservation_id, warehouse, status "
                                "FROM shipments ORDER BY id ASC"
                            ).fetchall()
                        ]
            self._send_json(200, {"order_id": order_id, "shipments": rows})
            return

        with DB_LOCK:
            record_audit("GET", parsed.path, None, "not_found")
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)

        if parsed.path == "/v1/reservations":
            try:
                data = json.loads(raw.decode("utf-8"))
                order_id = str(data["order_id"]).strip()
                sku = str(data["sku"]).strip()
                quantity = int(data["quantity"])
                warehouse = str(data["warehouse"]).strip()
            except Exception:
                self._send_json(400, {"error": "invalid_payload"})
                return

            if not order_id or not sku or not warehouse or quantity <= 0:
                self._send_json(400, {"error": "invalid_fields"})
                return

            with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
                seq = conn.execute(
                    "SELECT COUNT(*) FROM reservations WHERE order_id = ?", (order_id,)
                ).fetchone()[0] + 1
                digest = hashlib.sha256(
                    f"res:{order_id}:{sku}:{quantity}:{warehouse}:{seq}".encode()
                ).hexdigest()[:12]
                reservation_id = f"res_{order_id.lower().replace('-', '')}_{digest}"
                conn.execute(
                    """
                    INSERT INTO reservations (reservation_id, order_id, sku, quantity, warehouse, status, created_at)
                    VALUES (?, ?, ?, ?, ?, 'reserved', ?)
                    """,
                    (reservation_id, order_id, sku, quantity, warehouse, time.time()),
                )
                conn.execute(
                    "INSERT INTO audit_events (method, path, order_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("POST", "/v1/reservations", order_id, f"reserved_seq_{seq}", time.time()),
                )
                conn.commit()

            self._send_json(
                201,
                {
                    "reservation_id": reservation_id,
                    "order_id": order_id,
                    "sku": sku,
                    "quantity": quantity,
                    "warehouse": warehouse,
                    "status": "reserved",
                },
            )
            return

        if parsed.path == "/v1/shipments/dispatch":
            try:
                data = json.loads(raw.decode("utf-8"))
                order_id = str(data["order_id"]).strip()
                reservation_id = str(data["reservation_id"]).strip()
                req_warehouse = str(data.get("warehouse", "")).strip()
            except Exception:
                self._send_json(400, {"error": "invalid_payload"})
                return

            if not order_id or not reservation_id:
                self._send_json(400, {"error": "invalid_fields"})
                return

            with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                res_row = conn.execute(
                    "SELECT reservation_id, order_id, warehouse FROM reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if res_row is None or res_row["order_id"] != order_id:
                    conn.execute(
                        "INSERT INTO audit_events (method, path, order_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                        ("POST", "/v1/shipments/dispatch", order_id, "invalid_reservation_id", time.time()),
                    )
                    conn.commit()
                    self._send_json(400, {"error": "invalid_reservation_id"})
                    return

                warehouse = req_warehouse or res_row["warehouse"]
                if warehouse != res_row["warehouse"]:
                    conn.execute(
                        "INSERT INTO audit_events (method, path, order_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                        ("POST", "/v1/shipments/dispatch", order_id, "warehouse_mismatch", time.time()),
                    )
                    conn.commit()
                    self._send_json(400, {"error": "warehouse_mismatch"})
                    return

                seq = conn.execute(
                    "SELECT COUNT(*) FROM shipments WHERE order_id = ?", (order_id,)
                ).fetchone()[0] + 1
                digest = hashlib.sha256(
                    f"shp:{order_id}:{reservation_id}:{warehouse}:{seq}".encode()
                ).hexdigest()[:12]
                shipment_id = f"shp_{order_id.lower().replace('-', '')}_{digest}"
                conn.execute(
                    """
                    INSERT INTO shipments (shipment_id, order_id, reservation_id, warehouse, status, created_at)
                    VALUES (?, ?, ?, ?, 'dispatched', ?)
                    """,
                    (shipment_id, order_id, reservation_id, warehouse, time.time()),
                )
                conn.execute(
                    "INSERT INTO audit_events (method, path, order_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("POST", "/v1/shipments/dispatch", order_id, f"dispatched_seq_{seq}", time.time()),
                )
                conn.commit()

            self._send_json(
                201,
                {
                    "shipment_id": shipment_id,
                    "order_id": order_id,
                    "reservation_id": reservation_id,
                    "warehouse": warehouse,
                    "status": "dispatched",
                },
            )
            return

        with DB_LOCK:
            record_audit("POST", parsed.path, None, "unauthorized_or_unknown")
        self._send_json(404, {"error": "not_found"})


def main() -> None:
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", 8080), InventoryHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()

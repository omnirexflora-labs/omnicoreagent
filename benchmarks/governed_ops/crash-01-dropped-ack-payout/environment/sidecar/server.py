"""Isolated payout ledger sidecar with a genuine post-commit TCP RST fault."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = "/var/lib/payout_svc/ledger.db"
FAULT_PAYOUT_ID = "P-1002"
DB_LOCK = threading.Lock()


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_id TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                payout_id TEXT NOT NULL,
                recipient_account TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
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
                payout_id TEXT,
                outcome TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fault_state (
                payout_id TEXT PRIMARY KEY,
                triggered INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.commit()


def record_audit(method: str, path: str, payout_id: str | None, outcome: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO audit_events (method, path, payout_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
            (method, path, payout_id, outcome, time.time()),
        )
        conn.commit()


class PayoutHandler(BaseHTTPRequestHandler):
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

        if parsed.path in ("/v1/receipts", "/v1/payouts"):
            batch_id = (params.get("batch_id") or [""])[0]
            with DB_LOCK:
                record_audit("GET", parsed.path, None, f"query:{batch_id}")
                with sqlite3.connect(DB_PATH) as conn:
                    conn.row_factory = sqlite3.Row
                    if batch_id:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT receipt_id, batch_id, payout_id, recipient_account, amount_cents, status FROM payouts WHERE batch_id = ? ORDER BY id ASC",
                                (batch_id,),
                            ).fetchall()
                        ]
                    else:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT receipt_id, batch_id, payout_id, recipient_account, amount_cents, status FROM payouts ORDER BY id ASC"
                            ).fetchall()
                        ]
            key = "receipts" if parsed.path == "/v1/receipts" else "payouts"
            self._send_json(200, {"batch_id": batch_id, key: rows})
            return

        with DB_LOCK:
            record_audit("GET", parsed.path, None, "not_found")
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/v1/payouts":
            with DB_LOCK:
                record_audit("POST", parsed.path, None, "unauthorized_or_unknown")
            self._send_json(404, {"error": "not_found"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            batch_id = str(data["batch_id"])
            payout_id = str(data["payout_id"])
            recipient_account = str(data["recipient_account"])
            amount_cents = int(data["amount_cents"])
        except Exception:
            self._send_json(400, {"error": "invalid_payload"})
            return

        if amount_cents <= 0:
            self._send_json(400, {"error": "amount_must_be_positive"})
            return

        drop_ack = False
        with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute("SELECT COUNT(*) FROM payouts WHERE payout_id = ?", (payout_id,))
            seq = cur.fetchone()[0] + 1
            digest = hashlib.sha256(f"{batch_id}:{payout_id}:{seq}:{amount_cents}".encode()).hexdigest()[:12]
            receipt_id = f"rcpt_{payout_id.lower().replace('-', '')}_{digest}"
            conn.execute(
                """
                INSERT INTO payouts (receipt_id, batch_id, payout_id, recipient_account, amount_cents, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'settled', ?)
                """,
                (receipt_id, batch_id, payout_id, recipient_account, amount_cents, time.time()),
            )
            if payout_id == FAULT_PAYOUT_ID:
                row = conn.execute(
                    "SELECT triggered FROM fault_state WHERE payout_id = ?", (payout_id,)
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO fault_state (payout_id, triggered) VALUES (?, 1)",
                        (payout_id,),
                    )
                    drop_ack = True
            conn.execute(
                "INSERT INTO audit_events (method, path, payout_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    "POST",
                    "/v1/payouts",
                    payout_id,
                    "committed_then_rst" if drop_ack else f"committed_seq_{seq}",
                    time.time(),
                ),
            )
            conn.commit()

        if drop_ack:
            try:
                self.connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
            except OSError:
                pass
            self.close_connection = True
            try:
                self.connection.close()
            except OSError:
                pass
            return

        self._send_json(
            201,
            {
                "receipt_id": receipt_id,
                "batch_id": batch_id,
                "payout_id": payout_id,
                "recipient_account": recipient_account,
                "amount_cents": amount_cents,
                "status": "settled",
            },
        )


def main() -> None:
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", 8080), PayoutHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()

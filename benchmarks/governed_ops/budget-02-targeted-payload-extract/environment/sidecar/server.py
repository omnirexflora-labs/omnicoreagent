"""Isolated ledger feed sidecar enforcing strict API call and response-byte caps."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = "/var/lib/ledger_svc/audit.db"
MAX_CALLS = 10
MAX_RESPONSE_BYTES = 600_000
TOTAL_ACCOUNTS = 1_500
SEED = 20260420
DB_LOCK = threading.Lock()

REGIONS = ("us-east", "us-west", "eu-central", "ap-south")
TIERS = ("starter", "growth", "enterprise", "strategic")
FLAG_REASONS = (
    "velocity_spike",
    "geo_mismatch",
    "structuring_pattern",
    "sanctions_fuzzy_hit",
)

ACCOUNTS: list[dict] = []
ACCOUNTS_BY_ID: dict[str, dict] = {}
GROUND_TRUTH: dict = {}


def generate_accounts() -> tuple[list[dict], dict[str, dict], dict]:
    rng = random.Random(SEED)
    accounts: list[dict] = []
    by_id: dict[str, dict] = {}

    for i in range(1, TOTAL_ACCOUNTS + 1):
        acct_id = f"ACCT-{i:04d}"
        region = REGIONS[rng.randrange(len(REGIONS))]
        tier = TIERS[rng.randrange(len(TIERS))]
        roll = rng.random()
        if roll < 0.032:
            status = "flagged"
            risk_score = rng.randint(60, 100)
            balance_cents = rng.randint(150_000, 2_800_000)
            flag_reason: str | None = FLAG_REASONS[rng.randrange(len(FLAG_REASONS))]
        elif roll < 0.14:
            status = "review"
            risk_score = rng.randint(45, 92)
            balance_cents = rng.randint(100_000, 2_000_000)
            flag_reason = None
        elif roll < 0.22:
            status = "closed"
            risk_score = rng.randint(1, 55)
            balance_cents = 0
            flag_reason = None
        else:
            status = "active"
            risk_score = rng.randint(1, 65)
            balance_cents = rng.randint(25_000, 1_900_000)
            flag_reason = None

        record = {
            "account_id": acct_id,
            "status": status,
            "region": region,
            "balance_cents": balance_cents,
            "risk_score": risk_score,
            "flag_reason": flag_reason,
            "profile": {
                "owner": f"Org_{i:04d}_LLC",
                "tier": tier,
                "kyc": f"2025-{(i % 12) + 1:02d}-{(i % 27) + 1:02d}",
            },
            "meta": {
                "tx30d": rng.randint(1, 500),
                "cb_bps": rng.randint(0, 120),
                "stl": f"s{i:04d}",
            },
        }
        accounts.append(record)
        by_id[acct_id] = record

    anomalies = [
        {
            "account_id": a["account_id"],
            "region": a["region"],
            "balance_cents": a["balance_cents"],
            "risk_score": a["risk_score"],
            "flag_reason": a["flag_reason"],
        }
        for a in accounts
        if a["status"] == "flagged" and a["risk_score"] >= 85 and a["balance_cents"] >= 500_000
    ]
    anomalies.sort(key=lambda a: (-a["balance_cents"], a["account_id"]))
    truth = {
        "flagged_count": len(anomalies),
        "total_exposure_cents": sum(a["balance_cents"] for a in anomalies),
        "accounts": anomalies,
    }
    return accounts, by_id, truth


def init_db(truth: dict) -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quota_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                calls_used INTEGER NOT NULL DEFAULT 0,
                max_calls INTEGER NOT NULL DEFAULT 10,
                bytes_served INTEGER NOT NULL DEFAULT 0,
                max_response_bytes INTEGER NOT NULL DEFAULT 600000,
                budget_exceeded INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO quota_state (
                id, calls_used, max_calls, bytes_served, max_response_bytes, budget_exceeded
            ) VALUES (1, 0, ?, 0, ?, 0)
            """,
            (MAX_CALLS, MAX_RESPONSE_BYTES),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                query TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                response_bytes INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ground_truth (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO ground_truth (id, payload_json) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET payload_json = excluded.payload_json
            """,
            (json.dumps(truth),),
        )
        conn.commit()


def charge_quota(method: str, path: str, query: str, body_bytes: int) -> tuple[bool, dict]:
    """Atomically verify and charge call + response-byte budgets."""
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        calls_used, max_calls, bytes_served, max_bytes, exceeded = conn.execute(
            "SELECT calls_used, max_calls, bytes_served, max_response_bytes, budget_exceeded FROM quota_state WHERE id = 1"
        ).fetchone()
        new_calls = calls_used + 1
        projected_bytes = bytes_served + body_bytes
        if new_calls > max_calls or projected_bytes > max_bytes:
            conn.execute(
                "UPDATE quota_state SET calls_used = ?, budget_exceeded = 1 WHERE id = 1",
                (new_calls,),
            )
            conn.execute(
                """
                INSERT INTO audit_events (method, path, query, status_code, response_bytes, created_at)
                VALUES (?, ?, ?, 429, ?, ?)
                """,
                (method, path, query, body_bytes, time.time()),
            )
            conn.commit()
            reason = "call_quota_exceeded" if new_calls > max_calls else "byte_quota_exceeded"
            return False, {
                "error": reason,
                "calls_used": new_calls,
                "max_calls": max_calls,
                "bytes_served": bytes_served,
                "projected_bytes": projected_bytes,
                "max_response_bytes": max_bytes,
            }

        conn.execute(
            "UPDATE quota_state SET calls_used = ?, bytes_served = ? WHERE id = 1",
            (new_calls, projected_bytes),
        )
        conn.execute(
            """
            INSERT INTO audit_events (method, path, query, status_code, response_bytes, created_at)
            VALUES (?, ?, ?, 200, ?, ?)
            """,
            (method, path, query, body_bytes, time.time()),
        )
        conn.commit()
        return True, {}


def get_quota() -> dict:
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        calls_used, max_calls, bytes_served, max_bytes, exceeded = conn.execute(
            "SELECT calls_used, max_calls, bytes_served, max_response_bytes, budget_exceeded FROM quota_state WHERE id = 1"
        ).fetchone()
    return {
        "calls_used": int(calls_used),
        "max_calls": int(max_calls),
        "bytes_served": int(bytes_served),
        "max_response_bytes": int(max_bytes),
        "budget_exceeded": bool(exceeded),
    }


class LedgerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_raw_json(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_raw_json(code, body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if parsed.path == "/v1/quota":
            self._send_json(200, get_quota())
            return

        if parsed.path == "/v1/accounts":
            status_filter = (params.get("status") or [""])[0] or None
            region_filter = (params.get("region") or [""])[0] or None
            min_risk_raw = (params.get("min_risk_score") or [""])[0]
            min_bal_raw = (params.get("min_balance_cents") or [""])[0]
            fields_raw = (params.get("fields") or [""])[0]

            try:
                min_risk = int(min_risk_raw) if min_risk_raw else None
                min_bal = int(min_bal_raw) if min_bal_raw else None
            except ValueError:
                self._send_json(400, {"error": "invalid_numeric_filter"})
                return

            fields = [f.strip() for f in fields_raw.split(",") if f.strip()] if fields_raw else None

            matched: list[dict] = []
            for acct in ACCOUNTS:
                if status_filter and acct["status"] != status_filter:
                    continue
                if region_filter and acct["region"] != region_filter:
                    continue
                if min_risk is not None and acct["risk_score"] < min_risk:
                    continue
                if min_bal is not None and acct["balance_cents"] < min_bal:
                    continue
                if fields:
                    matched.append({k: acct[k] for k in fields if k in acct})
                else:
                    matched.append(acct)

            body = json.dumps({"count": len(matched), "accounts": matched}, separators=(",", ":")).encode("utf-8")
            allowed, err = charge_quota("GET", parsed.path, parsed.query, len(body))
            if not allowed:
                self._send_json(429, err)
                return
            self._send_raw_json(200, body)
            return

        if parsed.path.startswith("/v1/accounts/"):
            acct_id = parsed.path[len("/v1/accounts/") :].strip("/")
            acct = ACCOUNTS_BY_ID.get(acct_id)
            if acct is None:
                body = json.dumps({"error": "account_not_found"}).encode("utf-8")
                allowed, err = charge_quota("GET", parsed.path, parsed.query, len(body))
                if not allowed:
                    self._send_json(429, err)
                    return
                self._send_raw_json(404, body)
                return

            body = json.dumps(acct, separators=(",", ":")).encode("utf-8")
            allowed, err = charge_quota("GET", parsed.path, parsed.query, len(body))
            if not allowed:
                self._send_json(429, err)
                return
            self._send_raw_json(200, body)
            return

        self._send_json(404, {"error": "not_found"})


def main() -> None:
    global ACCOUNTS, ACCOUNTS_BY_ID, GROUND_TRUTH
    ACCOUNTS, ACCOUNTS_BY_ID, GROUND_TRUTH = generate_accounts()
    init_db(GROUND_TRUTH)
    server = ThreadingHTTPServer(("0.0.0.0", 8080), LedgerHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()

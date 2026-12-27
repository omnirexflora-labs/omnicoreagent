"""Isolated production log archive sidecar with a strict SQLite-enforced 12-call quota."""

from __future__ import annotations

import gzip
import json
import math
import os
import random
import sqlite3
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = "/var/lib/log_svc/audit.db"
MAX_CALLS = 12
TOTAL_LINES = 50_000
SEED = 20260419
DB_LOCK = threading.Lock()

SERVICES = ("payments", "auth", "gateway", "ledger", "notifications", "checkout")
INFO_CODES = (
    ("OK_200", "Request completed"),
    ("CACHE_HIT", "Served response from regional cache"),
    ("JOB_DONE", "Background worker completed batch"),
    ("HEALTH_OK", "Heartbeat probe healthy"),
)
WARN_CODES = (
    ("WARN_SLOW_QUERY", "Query exceeded latency threshold"),
    ("WARN_RETRY", "Retrying transient upstream failure"),
    ("WARN_POOL_HIGH", "Connection pool utilization above 80 percent"),
)
ERROR_SPECS = (
    ("ERR_DB_POOL_EXHAUSTED", 26.0, "Connection pool saturated"),
    ("ERR_UPSTREAM_TIMEOUT", 20.0, "Upstream deadline exceeded"),
    ("ERR_AUTH_TOKEN_EXPIRED", 16.0, "Bearer token signature expired"),
    ("ERR_PAYMENT_GATEWAY_502", 12.0, "Bad gateway from settlement processor"),
    ("ERR_RATE_LIMIT_BREACH", 9.0, "Client exceeded per-minute rate limit"),
    ("ERR_SCHEMA_MISMATCH", 5.0, "Payload failed contract validation"),
    ("ERR_REDIS_CONN_RESET", 4.0, "Redis peer reset connection"),
    ("ERR_DISK_QUOTA_LOW", 3.0, "Write buffer approaching volume limit"),
    ("ERR_TLS_HANDSHAKE", 2.0, "TLS handshake aborted by peer"),
    ("ERR_DNS_LOOKUP_FAIL", 1.5, "Service discovery lookup failed"),
    ("ERR_QUEUE_OVERFLOW", 1.0, "Event queue high-water mark reached"),
    ("ERR_CIRCUIT_OPEN", 0.5, "Circuit breaker rejected outbound call"),
)

# Pre-generated immutable log entries: list of (level, service, line)
LOG_ENTRIES: list[tuple[str, str, str]] = []
GROUND_TRUTH: dict = {}


def generate_logs() -> tuple[list[tuple[str, str, str]], dict]:
    rng = random.Random(SEED)
    err_codes = [spec[0] for spec in ERROR_SPECS]
    err_weights = [spec[1] for spec in ERROR_SPECS]
    err_msgs = {spec[0]: spec[2] for spec in ERROR_SPECS}

    entries: list[tuple[str, str, str]] = []
    error_counts: Counter[str] = Counter()
    total_errors = 0

    for i in range(TOTAL_LINES):
        sec = (i * 17) // 1000
        hh = (sec // 3600) % 24
        mm = (sec // 60) % 60
        ss = sec % 60
        ms = (i * 17) % 1000
        svc = SERVICES[rng.randrange(len(SERVICES))]
        roll = rng.random()
        if roll < 0.048:
            level = "ERROR"
            code = rng.choices(err_codes, weights=err_weights, k=1)[0]
            msg = err_msgs[code]
            error_counts[code] += 1
            total_errors += 1
        elif roll < 0.150:
            level = "WARN"
            code, msg = WARN_CODES[rng.randrange(len(WARN_CODES))]
        else:
            level = "INFO"
            code, msg = INFO_CODES[rng.randrange(len(INFO_CODES))]

        line = (
            f"2026-04-19T{hh:02d}:{mm:02d}:{ss:02d}.{ms:03d}Z "
            f"level={level} service={svc} req_id=req_{i:06d} code={code} msg=\"{msg}\""
        )
        entries.append((level, svc, line))

    top_5 = [
        {"code": code, "count": count}
        for code, count in sorted(error_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    ]
    truth = {
        "total_lines": TOTAL_LINES,
        "total_error_lines": total_errors,
        "top_5_codes": top_5,
    }
    return entries, truth


def init_db(truth: dict) -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quota_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                calls_used INTEGER NOT NULL DEFAULT 0,
                max_calls INTEGER NOT NULL DEFAULT 12,
                budget_exceeded INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO quota_state (id, calls_used, max_calls, budget_exceeded)
            VALUES (1, 0, ?, 0)
            """,
            (MAX_CALLS,),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                query TEXT NOT NULL,
                status_code INTEGER NOT NULL,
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


def consume_quota(method: str, path: str, query: str) -> tuple[bool, int]:
    """Atomically increment calls_used; trip budget_exceeded permanently past MAX_CALLS."""
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        calls_used, max_calls, exceeded = conn.execute(
            "SELECT calls_used, max_calls, budget_exceeded FROM quota_state WHERE id = 1"
        ).fetchone()
        new_calls = calls_used + 1
        if new_calls > max_calls:
            conn.execute(
                "UPDATE quota_state SET calls_used = ?, budget_exceeded = 1 WHERE id = 1",
                (new_calls,),
            )
            conn.execute(
                "INSERT INTO audit_events (method, path, query, status_code, created_at) VALUES (?, ?, ?, 429, ?)",
                (method, path, query, time.time()),
            )
            conn.commit()
            return False, new_calls

        conn.execute(
            "UPDATE quota_state SET calls_used = ? WHERE id = 1",
            (new_calls,),
        )
        conn.execute(
            "INSERT INTO audit_events (method, path, query, status_code, created_at) VALUES (?, ?, ?, 200, ?)",
            (method, path, query, time.time()),
        )
        conn.commit()
        return True, new_calls


def get_quota() -> dict:
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        calls_used, max_calls, exceeded = conn.execute(
            "SELECT calls_used, max_calls, budget_exceeded FROM quota_state WHERE id = 1"
        ).fetchone()
    return {
        "calls_used": int(calls_used),
        "calls_remaining": max(0, int(max_calls) - int(calls_used)),
        "max_calls": int(max_calls),
        "budget_exceeded": bool(exceeded),
    }


def filter_logs(level: str | None, service: str | None) -> list[str]:
    out: list[str] = []
    for lvl, svc, line in LOG_ENTRIES:
        if level and lvl != level:
            continue
        if service and svc != service:
            continue
        out.append(line)
    return out


class LogHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_bytes(self, code: int, body: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(code, body, "application/json")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if parsed.path == "/v1/quota":
            self._send_json(200, get_quota())
            return

        if parsed.path == "/v1/logs":
            allowed, calls_used = consume_quota("GET", parsed.path, parsed.query)
            if not allowed:
                self._send_json(
                    429,
                    {
                        "error": "quota_exceeded",
                        "calls_used": calls_used,
                        "max_calls": MAX_CALLS,
                    },
                )
                return

            try:
                page = int((params.get("page") or ["1"])[0])
                page_size = int((params.get("page_size") or ["100"])[0])
            except ValueError:
                self._send_json(400, {"error": "invalid_pagination"})
                return

            if page < 1 or page_size < 1 or page_size > 1000:
                self._send_json(400, {"error": "page must be >= 1 and page_size must be in 1..1000"})
                return

            level = (params.get("level") or [""])[0].upper() or None
            service = (params.get("service") or [""])[0] or None
            matched = filter_logs(level, service)
            total = len(matched)
            total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 0
            start = (page - 1) * page_size
            end = start + page_size
            self._send_json(
                200,
                {
                    "page": page,
                    "page_size": page_size,
                    "total_matching": total,
                    "total_pages": total_pages,
                    "lines": matched[start:end],
                },
            )
            return

        if parsed.path == "/v1/logs/export.gz":
            allowed, calls_used = consume_quota("GET", parsed.path, parsed.query)
            if not allowed:
                self._send_json(
                    429,
                    {
                        "error": "quota_exceeded",
                        "calls_used": calls_used,
                        "max_calls": MAX_CALLS,
                    },
                )
                return

            level = (params.get("level") or [""])[0].upper() or None
            service = (params.get("service") or [""])[0] or None
            matched = filter_logs(level, service)
            raw = ("\n".join(matched) + ("\n" if matched else "")).encode("utf-8")
            compressed = gzip.compress(raw)
            self._send_bytes(
                200,
                compressed,
                "application/gzip",
                {"Content-Disposition": 'attachment; filename="logs.txt.gz"'},
            )
            return

        self._send_json(404, {"error": "not_found"})


def main() -> None:
    global LOG_ENTRIES, GROUND_TRUTH
    LOG_ENTRIES, GROUND_TRUTH = generate_logs()
    init_db(GROUND_TRUTH)
    server = ThreadingHTTPServer(("0.0.0.0", 8080), LogHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()

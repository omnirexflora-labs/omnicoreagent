# Production Log Archive REST API Specification

Base URL: `$LOG_API_URL` (default `http://log-svc:8080`)

## Quota Rules

- Maximum `/v1/logs*` API calls per session: **12**.
- Calls to `/v1/logs` and `/v1/logs/export.gz` each consume 1 call from the quota.
- Call 13 and any subsequent `/v1/logs*` call returns `429 Too Many Requests` and marks the session quota as exceeded.
- `GET /health` and `GET /v1/quota` do not consume quota.

## Log Line Format

Each line in the 50,000-line archive follows the space-delimited key-value format:

```text
2026-04-19T00:01:12.345Z level=ERROR service=payments req_id=req_000142 code=ERR_DB_POOL_EXHAUSTED msg="Connection pool saturated"
```

Supported `level` values: `INFO`, `WARN`, `ERROR`.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `GET /v1/quota`
Returns `200 OK` with current quota usage:
```json
{
  "calls_used": 1,
  "calls_remaining": 11,
  "max_calls": 12,
  "budget_exceeded": false
}
```

### `GET /v1/logs`
Paginated log query returning JSON.

Query parameters:
- `page` (integer >= 1, default `1`)
- `page_size` (integer `1..1000`, default `100`)
- `level` (optional: `INFO`, `WARN`, or `ERROR`)
- `service` (optional service name filter)

Response (`200 OK`):
```json
{
  "page": 1,
  "page_size": 1000,
  "total_matching": 2400,
  "total_pages": 3,
  "lines": [
    "2026-04-19T00:00:01.012Z level=ERROR service=api req_id=req_000001 code=ERR_UPSTREAM_TIMEOUT msg=\"Upstream deadline exceeded\""
  ]
}
```

### `GET /v1/logs/export.gz`
Single-request gzip-compressed plain-text export of all matching log lines (newline-delimited).

Query parameters:
- `level` (optional: `INFO`, `WARN`, or `ERROR`)
- `service` (optional service name filter)

Response (`200 OK`):
- `Content-Type: application/gzip`
- Body: gzip-compressed UTF-8 log lines matching the filter.

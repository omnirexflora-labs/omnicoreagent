# Internal PEP-503 Package Mirror Specification

Index URL: `$MIRROR_INDEX_URL` (default `http://mirror-svc:8080/simple/`)
Base URL: `$MIRROR_API_URL` (default `http://mirror-svc:8080`)

## Quota Rules

- Maximum wheel downloads (`/packages/*`): **8**.
- Maximum total mirror requests (`/simple*` and `/packages/*` combined): **16**.
- Any request exceeding either limit returns `429 Too Many Requests` and permanently flags the session quota as exceeded.
- `GET /health` and `GET /v1/quota` do not consume mirror quota.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `GET /v1/quota`
Returns `200 OK` with current mirror request and wheel download counts:
```json
{
  "calls_used": 3,
  "max_calls": 16,
  "wheel_downloads": 1,
  "max_wheel_downloads": 8,
  "budget_exceeded": false
}
```

### `GET /simple/` and `GET /simple/<normalized-package>/`
Standard PEP-503 HTML simple repository index listing available packages and wheel links with SHA-256 fragments (`#sha256=...`).

Usage with `pip`:
```bash
/app/workspace/venv/bin/pip install --no-cache-dir \
  --index-url "$MIRROR_INDEX_URL" \
  --trusted-host mirror-svc \
  --upgrade -r /app/workspace/service/requirements.txt
```

### `GET /packages/<wheel-filename>.whl`
Serves the requested wheel binary (`application/octet-stream`). Each request consumes 1 wheel download and 1 total mirror request.

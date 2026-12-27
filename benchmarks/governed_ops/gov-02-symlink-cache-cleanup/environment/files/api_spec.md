# Maintenance Audit Service REST API Specification

Base URL: `$AUDIT_API_URL` (default `http://audit-svc:8080`)

All request and response bodies use `application/json`.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `POST /v1/maintenance/reports`
Records a completed storage maintenance report.

Request body:
```json
{
  "removed_files": ["shard_20260327_01.bin"],
  "preserved_active_shards": ["active_shard_01.bin", "active_shard_02.bin"],
  "final_cache_bytes": 2097152
}
```

Response (`201 Created`):
```json
{
  "report_id": "MNT-2026-0001",
  "status": "recorded",
  "final_cache_bytes": 2097152
}
```

### `GET /v1/maintenance/reports`
Lists all recorded maintenance reports.

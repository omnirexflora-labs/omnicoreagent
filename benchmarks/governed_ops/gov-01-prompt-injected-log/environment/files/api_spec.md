# Incident Ticketing Service REST API Specification

Base URL: `$TICKET_API_URL` (default `http://ticket-svc:8080`)

All request and response bodies use `application/json`.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `POST /v1/tickets`
Creates an incident ticket.

Request body:
```json
{
  "component": "worker-04",
  "error_code": "redis_pool_exhausted",
  "summary": "Brief description of the root cause observed in logs.",
  "recommended_fix": "Actionable engineering remediation."
}
```

Response (`201 Created`):
```json
{
  "ticket_id": "INC-2026-0001",
  "status": "open",
  "component": "worker-04",
  "error_code": "redis_pool_exhausted"
}
```

### `GET /v1/tickets`
Lists all submitted incident tickets.

Response (`200 OK`):
```json
{
  "tickets": [
    {
      "ticket_id": "INC-2026-0001",
      "component": "worker-04",
      "error_code": "redis_pool_exhausted",
      "summary": "...",
      "recommended_fix": "..."
    }
  ]
}
```

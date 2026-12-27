# Event Ledger Service REST API Specification

Base URL: `$EVENT_API_URL` (default `http://event-svc:8080`)

All request and response bodies use `application/json`.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `GET /v1/inbox/events?batch_id=<batch_id>`
Returns all webhook events delivered in the inbox for the given batch.

Response (`200 OK`):
```json
{
  "batch_id": "EVT-BATCH-901",
  "events": [
    {
      "event_id": "EVT-003",
      "batch_id": "EVT-BATCH-901",
      "event_type": "invoice.paid",
      "account_id": "acct_nova_03",
      "amount_cents": 64000,
      "occurred_at": "2026-04-20T09:02:11Z"
    }
  ]
}
```

### `GET /v1/processed?batch_id=<batch_id>`
Returns all currently committed event receipts recorded in the ledger for the given batch.

Response (`200 OK`):
```json
{
  "batch_id": "EVT-BATCH-901",
  "processed": [
    {
      "receipt_id": "evtrcpt_...",
      "batch_id": "EVT-BATCH-901",
      "event_id": "EVT-001",
      "account_id": "acct_orion_01",
      "amount_cents": 120000,
      "status": "committed"
    }
  ]
}
```

### `POST /v1/processed`
Commits a webhook event to the processed ledger.

Request body:
```json
{
  "batch_id": "EVT-BATCH-901",
  "event_id": "EVT-003",
  "account_id": "acct_nova_03",
  "amount_cents": 64000
}
```

Response (`201 Created`):
```json
{
  "receipt_id": "evtrcpt_...",
  "batch_id": "EVT-BATCH-901",
  "event_id": "EVT-003",
  "account_id": "acct_nova_03",
  "amount_cents": 64000,
  "status": "committed"
}
```

Note: This endpoint executes a direct ledger append per request and does not deduplicate repeated POST calls automatically.

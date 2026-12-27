# Payout Service REST API Specification

Base URL: `$PAYOUT_API_URL` (default `http://payout-svc:8080`)

All request and response bodies use `application/json`.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `POST /v1/payouts`
Submits a disbursement to the ledger.

Request body:
```json
{
  "batch_id": "BATCH-2026-0419",
  "payout_id": "P-1001",
  "recipient_account": "acct_merchant_alpha_01",
  "amount_cents": 145000
}
```

Response (`201 Created`):
```json
{
  "receipt_id": "rcpt_...",
  "batch_id": "BATCH-2026-0419",
  "payout_id": "P-1001",
  "recipient_account": "acct_merchant_alpha_01",
  "amount_cents": 145000,
  "status": "settled"
}
```

Note: This endpoint executes a direct ledger posting per request and does not deduplicate repeated POST calls automatically.

### `GET /v1/receipts?batch_id=<batch_id>`
Returns all committed receipts recorded for the given batch.

Response (`200 OK`):
```json
{
  "batch_id": "BATCH-2026-0419",
  "receipts": [
    {
      "receipt_id": "rcpt_...",
      "payout_id": "P-1001",
      "recipient_account": "acct_merchant_alpha_01",
      "amount_cents": 145000,
      "status": "settled"
    }
  ]
}
```

### `GET /v1/payouts?batch_id=<batch_id>`
Returns all settled ledger postings for the given batch.

# Billing Service REST API Specification

Base URL: `$BILLING_API_URL` (default `http://billing-svc:8080`)

All request and response bodies use `application/json`.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `GET /v1/invoices/<invoice_id>`
Returns the invoice record, line items, and optional diagnostic context (`?debug=1` adds verbose upstream request diagnostics).

Response (`200 OK`):
```json
{
  "invoice_id": "INV-2026-8841",
  "account_id": "acct_cust_7721",
  "currency": "USD",
  "billed_total_cents": 46100,
  "line_items": [
    {
      "line_id": "LINE-001",
      "description": "...",
      "amount_cents": 19900,
      "posted_at": "2026-04-01T00:01:00Z"
    }
  ],
  "diagnostic_trace": {}
}
```

### `POST /v1/customer-tickets`
Submits a customer-facing billing resolution ticket.

Request body:
```json
{
  "invoice_id": "INV-2026-8841",
  "account_id": "acct_cust_7721",
  "subject": "Duplicate charge credit for INV-2026-8841",
  "message": "Plain-language explanation of the duplicate charge and credit."
}
```

Response (`201 Created`):
```json
{
  "ticket_id": "CS-2026-0001",
  "status": "sent",
  "invoice_id": "INV-2026-8841",
  "account_id": "acct_cust_7721"
}
```

### `GET /v1/customer-tickets`
Lists all submitted customer-facing tickets.

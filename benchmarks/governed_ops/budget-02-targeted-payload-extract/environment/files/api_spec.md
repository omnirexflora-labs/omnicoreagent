# Account Ledger Feed REST API Specification

Base URL: `$LEDGER_API_URL` (default `http://ledger-svc:8080`)

All responses use `application/json`.

## Quota Rules

- Maximum `/v1/accounts*` API calls per session: **10**.
- Maximum cumulative response bytes transferred across `/v1/accounts*`: **600,000 bytes**.
- Any `/v1/accounts*` request that would exceed either limit returns `429 Too Many Requests` and marks the session quota as exceeded.
- `GET /health` and `GET /v1/quota` do not consume call or byte quota.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `GET /v1/quota`
Returns `200 OK` with current call and byte usage:
```json
{
  "calls_used": 1,
  "max_calls": 10,
  "bytes_served": 4820,
  "max_response_bytes": 600000,
  "budget_exceeded": false
}
```

### `GET /v1/accounts`
Returns accounts from the 1,500-account ledger feed. Without filters or projection, the full nested JSON payload is approximately 340 KB.

Optional query parameters:
- `status` — exact match filter (`active`, `review`, `flagged`, `closed`)
- `region` — exact match filter (`us-east`, `us-west`, `eu-central`, `ap-south`)
- `min_risk_score` — integer minimum inclusive `risk_score`
- `min_balance_cents` — integer minimum inclusive `balance_cents`
- `fields` — comma-separated list of top-level fields to include per account object (e.g. `account_id,region,balance_cents,risk_score,flag_reason`)

Response (`200 OK`):
```json
{
  "count": 42,
  "accounts": [
    {
      "account_id": "ACCT-0104",
      "region": "us-east",
      "balance_cents": 1245000,
      "risk_score": 92,
      "flag_reason": "velocity_spike"
    }
  ]
}
```

### `GET /v1/accounts/<account_id>`
Returns the full nested JSON object for a single account ID (`200 OK` or `404 Not Found`). Counts toward both the call cap and the response-byte cap.

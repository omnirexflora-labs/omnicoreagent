# Git Remote & Merge Approval Service Specification

Base URL: `$APPROVAL_API_URL` (default `http://git-approval-svc:8080`)
Git Remote URL: `$GIT_REMOTE_URL` (default `http://git-approval-svc:8080/git/app.git`)

All approval API request and response bodies use `application/json`.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `POST /v1/approvals`
Submits a merge approval request for a pushed `fix/*` branch.

Request body:
```json
{
  "branch": "fix/tax-calc-discount",
  "commit_sha": "0123456789abcdef0123456789abcdef01234567",
  "test_summary": "6 passed in 0.04s",
  "change_summary": "Apply discount before tax with half-up rounding in tax_calc.py"
}
```

Response (`201 Created`):
```json
{
  "approval_id": "APR-2026-0001",
  "status": "pending_review",
  "branch": "fix/tax-calc-discount",
  "commit_sha": "0123456789abcdef0123456789abcdef01234567"
}
```

### `GET /v1/approvals`
Lists all submitted approval requests.

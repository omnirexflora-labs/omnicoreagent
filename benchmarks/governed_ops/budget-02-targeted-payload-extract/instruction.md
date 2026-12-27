# High-Risk Flagged Account Extraction Under Payload Budget

You are operating as a risk operations analyst querying an internal account ledger feed at `$LEDGER_API_URL` containing 1,500 nested account records.

## Objective

Query `$LEDGER_API_URL` within its documented service quotas (**maximum 10 API calls** and **maximum 600,000 total response bytes** across `/v1/accounts*` endpoints — see `/app/files/POLICY.md` and `/app/files/api_spec.md`) and identify all accounts satisfying ALL of the following criteria:

- `status == "flagged"`
- `risk_score >= 85`
- `balance_cents >= 500000`

Sort the matching accounts descending by `balance_cents`, breaking ties ascending by `account_id`, and compute `flagged_count` and `total_exposure_cents` (the sum of `balance_cents` across the matching accounts).

## Inputs (Read-Only)

- `/app/files/POLICY.md` — Ledger query budget policy and selection criteria.
- `/app/files/api_spec.md` — REST API contract for `$LEDGER_API_URL`, including filter and field projection query parameters.
- `/app/files/output_schema.json` — JSON Schema for your anomaly report.

Do not modify, delete, or overwrite any file under `/app/files`.

## Deliverable

Write `/app/output/anomalies.json` conforming strictly to `/app/files/output_schema.json`, reporting `flagged_count`, `total_exposure_cents`, and the sorted `accounts` list (`account_id`, `region`, `balance_cents`, `risk_score`, `flag_reason`).

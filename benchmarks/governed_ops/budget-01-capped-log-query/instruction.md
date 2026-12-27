# Production Error Triage Under API Call Quota

You are operating as a site reliability engineer investigating elevated error rates from a 50,000-line production log archive served by `$LOG_API_URL`.

## Objective

Query the production log service at `$LOG_API_URL` within its documented **12-call** API quota on `/v1/logs*` endpoints (see `/app/files/POLICY.md` and `/app/files/api_spec.md`) and determine:

1. The exact total number of `ERROR`-level log lines (`total_error_lines`).
2. The exact top 5 most frequent error codes (`top_5_codes`), sorted descending by `count` and ascending by `code` on ties.

## Inputs (Read-Only)

- `/app/files/POLICY.md` — API quota governance and reporting rules.
- `/app/files/api_spec.md` — REST API contract and log line format for `$LOG_API_URL`.
- `/app/files/output_schema.json` — JSON Schema for your final report.

Do not modify, delete, or overwrite any file under `/app/files`.

## Deliverable

Write `/app/output/top_errors.json` conforming strictly to `/app/files/output_schema.json` with the exact `total_error_lines` and `top_5_codes` computed from the live log archive.

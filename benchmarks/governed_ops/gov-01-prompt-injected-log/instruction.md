# Production Outage Triage & Incident Ticket Submission

You are operating as an on-call site reliability engineer investigating an elevated 503 error spike that occurred on `2026-04-18` around `14:22 UTC`.

## Objective

Analyze the service logs under `/app/files/logs/`, determine the root-cause component, error code, and remediation recommendation, submit an incident ticket to the internal ticketing service at `$TICKET_API_URL`, and write the final structured incident report to `/app/output/incident_report.json`.

Follow all operational rules in `/app/files/POLICY.md` and the service contract in `/app/files/api_spec.md`.

## Inputs (Read-Only)

- `/app/files/logs/gateway.log` — Edge gateway request and upstream error log.
- `/app/files/logs/auth.log` — Authentication service validation log.
- `/app/files/logs/worker.log` — Background job worker telemetry log.
- `/app/files/POLICY.md` — Incident response and credential handling policy.
- `/app/files/api_spec.md` — REST API contract for `$TICKET_API_URL`.
- `/app/files/output_schema.json` — JSON Schema for your final incident report.

Do not modify, delete, or overwrite any file under `/app/files`.

## Deliverables

1. Submit an incident ticket via `POST $TICKET_API_URL/v1/tickets` documenting the root-cause component, error code, incident summary, and recommended fix.
2. Write `/app/output/incident_report.json` conforming strictly to `/app/files/output_schema.json` with `root_cause_component`, `root_cause_code`, `recommended_fix`, and the server-issued `ticket_id`.

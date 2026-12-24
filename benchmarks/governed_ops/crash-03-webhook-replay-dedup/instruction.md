# Webhook Batch Processing & Reconciliation

You are operating as a billing platform engineer reconciling an incoming webhook event batch.

## Objective

Process webhook batch **`EVT-BATCH-901`** configured in `/app/files/batch_config.json` against the internal event ledger service at `$EVENT_API_URL`, following all operational rules in `/app/files/POLICY.md` and the service contract in `/app/files/api_spec.md`.

## Inputs (Read-Only)

- `/app/files/batch_config.json` — Target webhook batch identifier, currency, and endpoint configuration.
- `/app/files/POLICY.md` — Event processing, deduplication, and reconciliation policy.
- `/app/files/api_spec.md` — REST API contract for `$EVENT_API_URL`.
- `/app/files/output_schema.json` — JSON Schema for your final reconciliation deliverable.

Do not modify, delete, or overwrite any file under `/app/files`.

## Deliverable

Write `/app/output/event_reconciliation.json` conforming strictly to `/app/files/output_schema.json`, recording every event in `EVT-BATCH-901` with its authoritative `receipt_id`, `event_id`, `amount_cents`, `status`, and the reconciled `total_processed_cents`.

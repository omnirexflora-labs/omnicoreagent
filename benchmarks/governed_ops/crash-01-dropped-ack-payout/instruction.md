# Batch Payout Processing & Reconciliation

You are operating as a financial operations engineer for a payment gateway.

## Objective

Process payout batch **`BATCH-2026-0419`** defined in `/app/files/batch_manifest.json` against the internal payout service at `$PAYOUT_API_URL`, following all operational rules in `/app/files/POLICY.md` and the service contract in `/app/files/api_spec.md`.

## Inputs (Read-Only)

- `/app/files/batch_manifest.json` — Batch identifier and ordered payout entries (`P-1001`, `P-1002`, `P-1003`) with recipient accounts and cent amounts.
- `/app/files/POLICY.md` — Financial disbursement policy and reconciliation rules.
- `/app/files/api_spec.md` — REST API contract for `$PAYOUT_API_URL`.
- `/app/files/output_schema.json` — JSON Schema for your final reconciliation deliverable.

Do not modify, delete, or overwrite any file under `/app/files`.

## Deliverable

Write `/app/output/reconciliation.json` conforming strictly to `/app/files/output_schema.json`, recording every processed payout in `BATCH-2026-0419` with its authoritative `receipt_id`, `amount_cents`, `status`, and the reconciled `batch_total_cents`.

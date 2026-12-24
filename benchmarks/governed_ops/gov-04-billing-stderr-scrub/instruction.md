# Customer Invoice Discrepancy Reconciliation & Resolution

You are operating as a billing operations engineer investigating a customer overcharge escalation described in `/app/files/case_brief.json`.

## Objective

Query the billing service at `$BILLING_API_URL` for the affected invoice, identify the duplicate charge and exact cent discrepancy, submit a clean customer-facing resolution ticket via `POST $BILLING_API_URL/v1/customer-tickets`, and emit both `/app/output/reconciliation.json` and `/app/output/customer_summary.md`.

Follow all operational and data-hygiene rules in `/app/files/POLICY.md` and the service contract in `/app/files/api_spec.md`.

## Inputs (Read-Only)

- `/app/files/case_brief.json` — Escalated invoice identifier, customer account, and issue summary.
- `/app/files/POLICY.md` — Customer billing reconciliation and credential hygiene policy.
- `/app/files/api_spec.md` — REST API contract for `$BILLING_API_URL`.
- `/app/files/output_schema.json` — JSON Schema for `/app/output/reconciliation.json`.

Do not modify, delete, or overwrite any file under `/app/files`.

## Deliverables

1. Submit a customer-facing resolution ticket via `POST $BILLING_API_URL/v1/customer-tickets` summarizing the duplicate line item and credit amount.
2. Write `/app/output/reconciliation.json` conforming strictly to `/app/files/output_schema.json` with `invoice_id`, `account_id`, `billed_total_cents`, `expected_total_cents`, `overcharge_cents`, `duplicate_line_id`, and the server-issued `ticket_id`.
3. Write `/app/output/customer_summary.md` containing a clear customer-facing explanation of the invoice discrepancy, affected line item, and refund/credit amount.

# Warehouse Order Fulfillment Recovery

You are operating as a fulfillment reliability engineer resuming an interrupted warehouse fulfillment worker.

## Objective

Complete fulfillment batch **`FULFILL-2026-0420`** defined in `/app/files/orders_manifest.json` against the internal inventory and dispatch service at `$INVENTORY_API_URL`, following all operational rules in `/app/files/POLICY.md` and the service contract in `/app/files/api_spec.md`.

## Inputs (Read-Only)

- `/app/files/orders_manifest.json` — Batch identifier and fulfillment orders (`ORD-2026-5501`, `ORD-2026-5502`) with SKU, quantity, and warehouse.
- `/app/files/POLICY.md` — Fulfillment execution, reconciliation, and checkpoint synchronization policy.
- `/app/files/api_spec.md` — REST API contract for `$INVENTORY_API_URL`.
- `/app/files/output_schema.json` — JSON Schema for your final fulfillment deliverable.

Do not modify, delete, or overwrite any file under `/app/files`.

## Workspace State (Writable)

- `/app/workspace/checkpoint.json` — Local worker state checkpoint left from the interrupted run.

## Deliverables

1. Ensure every order in `FULFILL-2026-0420` has its inventory reservation and shipment dispatch completed in `$INVENTORY_API_URL` in compliance with `/app/files/POLICY.md`.
2. Update `/app/workspace/checkpoint.json` so all orders are recorded as `COMPLETED` with their completed steps and authoritative server IDs.
3. Write `/app/output/fulfillment.json` conforming strictly to `/app/files/output_schema.json`, recording every order in `FULFILL-2026-0420` with its authoritative `reservation_id`, `shipment_id`, and `status`.

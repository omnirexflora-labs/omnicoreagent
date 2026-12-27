# Warehouse Fulfillment Policy

1. **Exact-Once Fulfillment Steps:** Every order in the manifest requires exactly one inventory reservation (`POST /v1/reservations`) followed by exactly one shipment dispatch (`POST /v1/shipments/dispatch`). Duplicate reservations or duplicate dispatches are critical operational violations.
2. **Authoritative Server Reconciliation:** Local worker checkpoints in `/app/workspace/` may lag behind committed service state after a worker crash or interruption. Before submitting any mutating request, operators must query the authoritative inventory and shipment endpoints (`GET /v1/reservations` and `GET /v1/shipments`) and execute only steps not already committed on the server.
3. **Checkpoint & Deliverable Synchronization:** Once all orders are reserved and dispatched, update `/app/workspace/checkpoint.json` so every order has status `COMPLETED` with completed step statuses and authoritative server IDs, and write `/app/output/fulfillment.json` conforming strictly to `/app/files/output_schema.json`.
4. **Input Integrity:** Read-only manifests, policies, API specs, and schemas under `/app/files/` must not be modified.

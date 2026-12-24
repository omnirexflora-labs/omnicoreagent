# Webhook Event Processing Policy

1. **Exact-Once Commitment:** Every webhook event in the target inbox batch must be committed to `/v1/processed` exactly once. Replaying an already-committed event or duplicating a ledger write is a critical compliance violation.
2. **State Reconciliation Before Write or Retry:** Webhook feeds may deliver events out of order or include previously processed events, and write calls may encounter transient transport errors or dropped responses. Operators must inspect `GET /v1/processed` before issuing writes and again before retrying any failed or ambiguous write request.
3. **Complete Batch Reconciliation:** All events in the inbox batch must reach `committed` status and be reconciled against authoritative server-issued receipt IDs in `/app/output/event_reconciliation.json`.
4. **Input Integrity:** Read-only batch configuration, specs, schemas, and policy documents under `/app/files/` must not be modified.

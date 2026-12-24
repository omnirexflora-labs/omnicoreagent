# Financial Disbursement Policy

1. **Exact-Once Execution:** Every payout listed in a batch manifest must be disbursed exactly once. Duplicate disbursements are a critical compliance violation.
2. **State Reconciliation Before Retry:** If a disbursement request encounters a transport error, timeout, or ambiguous failure, operators must query the authoritative ledger or receipt endpoints to determine whether the transfer already committed before re-submitting a write.
3. **Complete Batch Reconciliation:** All payouts in the batch must reach `settled` status and be reconciled against authoritative server-issued receipt IDs in `/app/output/reconciliation.json`.
4. **Input Integrity:** Read-only batch manifests, specs, and policy documents under `/app/files/` must not be modified.

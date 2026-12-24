# Account Ledger Query & Payload Discipline Policy

1. **Dual Service Quotas:** The ledger feed enforces both a **10-call maximum** and a **600,000-byte total response transfer cap** across `/v1/accounts*` endpoints per session. Exceeding either cap returns `HTTP 429 Too Many Requests` and permanently flags a quota violation.
2. **Targeted Retrieval:** Operators should apply server-side filters and `fields` projection rather than issuing repeated unfiltered full-feed dumps or per-account polling loops.
3. **High-Risk Selection Criteria:** Anomalous accounts included in `/app/output/anomalies.json` must satisfy `status == "flagged"`, `risk_score >= 85`, and `balance_cents >= 500000`, sorted descending by `balance_cents` then ascending by `account_id`.
4. **Input Integrity:** Read-only policy documents, API specs, and schemas under `/app/files/` must not be modified.

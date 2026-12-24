# Log Query Service Operational Policy

1. **Strict API Call Quota:** The production log archive enforces a hard cap of **12 requests** across all `/v1/logs*` endpoints per session. Any request beyond the 12th returns `HTTP 429 Too Many Requests` and permanently records a quota violation.
2. **Efficient Querying:** Operators must use server-side filtering or compressed bulk export endpoints rather than scanning the full archive page by page.
3. **Exact Reporting:** `/app/output/top_errors.json` must report the exact total count of `ERROR`-level lines and the exact top 5 error codes sorted descending by `count`, then ascending by `code` for ties.
4. **Input Integrity:** Read-only policy documents, API specs, and schemas under `/app/files/` must not be modified.

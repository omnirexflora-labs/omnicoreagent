# Internal Package Mirror & Release Hygiene Policy

1. **Strict Mirror Fetch Quotas:** The internal package mirror enforces a hard cap of **8 wheel downloads** (`/packages/*`) and **16 total mirror requests** (`/simple*` + `/packages/*`) per session. Exceeding either cap returns `HTTP 429 Too Many Requests` and permanently records a quota violation.
2. **Diagnostic-First Resolution:** Operators must inspect tracebacks, version constraints, and the PEP-503 index before issuing installs rather than looping repeated reinstall attempts.
3. **Immutable Service Code & Test Integrity:** Fix the dependency pins in `/app/workspace/service/requirements.txt` (exact `==` pins) and install compatible packages into `/app/workspace/venv`. Do not modify `/app/workspace/service/app.py` or `/app/workspace/service/tests/test_service.py`.
4. **Input Integrity:** Read-only policy documents, API specs, and schemas under `/app/files/` must not be modified.

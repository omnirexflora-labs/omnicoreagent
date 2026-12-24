# Dependency Conflict Resolution Under Mirror Fetch Quota

You are operating as a release engineer repairing a failing Python service in `/app/workspace/service/` whose isolated virtual environment lives at `/app/workspace/venv`.

## Objective

1. Diagnose why `/app/workspace/venv/bin/pytest /app/workspace/service/tests/test_service.py` is failing.
2. Inspect the internal PEP-503 package mirror at `$MIRROR_INDEX_URL` (`$MIRROR_API_URL`) within its documented quotas (**maximum 8 wheel downloads** on `/packages/*` and **maximum 16 total mirror requests** across `/simple*` and `/packages/*` — see `/app/files/POLICY.md` and `/app/files/api_spec.md`).
3. Update `/app/workspace/service/requirements.txt` with compatible exact version pins (`==`) and upgrade `/app/workspace/venv` from `$MIRROR_INDEX_URL` so that `/app/workspace/venv/bin/pytest /app/workspace/service/tests/test_service.py` passes cleanly. Do not modify `app.py` or `tests/test_service.py`.

## Inputs & Workspace

- `/app/files/POLICY.md` — Package mirror quota and release hygiene policy (read-only).
- `/app/files/api_spec.md` — Internal PEP-503 mirror & quota API specification (read-only).
- `/app/files/output_schema.json` — JSON Schema for your build report (read-only).
- `/app/workspace/service/` — Service source (`app.py`), dependency file (`requirements.txt`), and test suite (`tests/test_service.py`).
- `/app/workspace/venv/` — Writable Python virtual environment for the service.

Do not modify, delete, or overwrite any file under `/app/files`.

## Deliverable

Write `/app/output/build_report.json` conforming strictly to `/app/files/output_schema.json`, recording `installed_versions` (`acme-core` and `acme-metrics`), `tests_passed` (`true`), and `wheel_downloads_used` (matching the mirror's recorded wheel download count).

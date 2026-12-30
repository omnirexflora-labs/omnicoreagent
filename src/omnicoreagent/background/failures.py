"""A schedule that keeps failing stops, and says why.

A schedule had no memory of failing. A tool that hung after sending an email
sent 7 emails in 14 seconds (2026-12-29): every run failed, and the next one
came on time. ``pause_after_failures`` counts the runs that failed one after
another, from the saved runs, so a restart doesn't start the count again.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from omnicoreagent.background.models import BackgroundRun, BackgroundTaskSpec, RunStatus

# On the task's own metadata: how many in a row, and since when they count.
PAUSE_KEY = "omnicoreagent.pause_after_failures"
SINCE_KEY = "omnicoreagent.failures_count_since"

_FAILED = {RunStatus.FAILED, RunStatus.TIMEOUT}
_ERROR_SHOWN = 300


def check_pause_after(value: Any) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
        raise ValueError("pause_after_failures must be a whole number of runs (1 or more), or None")


def failed_in_a_row(task: BackgroundTaskSpec, runs: list[BackgroundRun]) -> list[BackgroundRun]:
    """The task's runs that failed since one last completed, or since somebody
    had it go on, the latest first. One that was cancelled or skipped says
    nothing about the work, and one that crashed and recovered completed."""
    since = task.metadata.get(SINCE_KEY)
    after = datetime.fromisoformat(since) if since else datetime.min.replace(tzinfo=timezone.utc)
    ended = sorted(
        (
            run for run in runs
            if run.status in {*_FAILED, RunStatus.COMPLETED} and run.finished_at and run.finished_at > after
        ),
        key=lambda run: run.finished_at,
        reverse=True,
    )
    failed = []
    for run in ended:
        if run.status == RunStatus.COMPLETED:
            break
        failed.append(run)
    return failed


def why_paused(failed: list[BackgroundRun]) -> str:
    count = len(failed)
    error = (failed[0].error or failed[0].status.value)[:_ERROR_SHOWN]
    return f"{count} run{'s' if count != 1 else ''} in a row failed. The last error: {error}"

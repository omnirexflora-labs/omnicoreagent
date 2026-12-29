"""How a stop is written on the schedules and runs it holds back."""

from __future__ import annotations

from omnicoreagent.background.models import AgentStop

_STOPPED = "Agent stopped"


def stopped(stop: AgentStop) -> str:
    why = f": {stop.reason}" if stop.reason else ""
    return f"{_STOPPED} at {stop.stopped_at.strftime('%Y-%m-%d %H:%M UTC')}{why}"


def was_stopped(paused_reason: str | None) -> bool:
    """Whether a schedule was paused by its agent's stop, not on its own."""
    return (paused_reason or "").startswith(_STOPPED)

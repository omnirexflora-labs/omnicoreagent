"""Goals that an agent sets itself, once your code lets it.

``register_agent(..., creates_goals=True)`` gives the agent three tools:
``create_goal``, ``my_goals`` and ``stop_goal``. What it sets is a goal like any
other, with limits, because nobody typed it in: it always has an end date, never
later than that of the goal it came from; it spends from that goal's budget; one
piece of work can only have a few open; and somebody else decides that it is met.

An agent on 0.8.2 that could plan its own work made 49 tasks in 8 seconds
(2026-12-29), each run planning two more. So a goal set during background work
does not start at once: it waits for the shortest gap between two wake-ups.
"""

from __future__ import annotations

from collections.abc import Callable
import hashlib
from typing import Any

from pydantic import Field, field_validator

from omnicoreagent.background.goal_models import DEVELOPER, Goal
from omnicoreagent.background.models import StrictModel
from omnicoreagent.core.runs import current_run
from omnicoreagent.core.tools.local_tools_registry import Tool

CREATE, LIST, STOP = "create_goal", "my_goals", "stop_goal"


class AgentGoals(StrictModel):
    """What an agent may set for itself."""

    # Open at one time from one conversation, or under one goal and all below it.
    at_most: int = Field(default=5, ge=1)
    # The furthest end date it can give a goal.
    longest: str = "90d"
    # Limits of governance's budgets for each goal it sets, besides those of the
    # goal above it.
    budget: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("longest")
    @classmethod
    def _longest(cls, value: str) -> str:
        from omnicoreagent.background.goals import seconds_of

        seconds_of(value, "longest")
        return value


class AgentGoalTools:
    """The tools for one piece of work: a conversation, a task or a goal."""

    def __init__(self, goals: Any, agent_id: str, origin: str, *, above: Goal | None = None,
                 in_background: bool = False) -> None:
        self._goals = goals
        self._agent_id = agent_id
        self._origin = origin
        self._above = above
        self._in_background = in_background
        # Whether this run has heard which of its goals somebody stopped.
        self._told = False

    async def create_goal(
        self,
        outcome: str,
        ends_at: str,
        results: list[Any] | None = None,
        check_every: str = "1d",
    ) -> dict[str, Any]:
        from omnicoreagent.background.goals import is_the_outcome_of

        run = current_run()
        run_id = run.run_id if run is not None else self._origin
        stopped = [] if self._told else await self._goals._stopped_by_others(self._agent_id, self._origin)
        self._told = True
        if stopped and not any(is_the_outcome_of(item, outcome) for item in stopped):
            # Once in a run: the same goal in other words can't be told from new work.
            raise ValueError(
                "Nothing is set yet. Goals you set before were stopped: "
                + "; ".join(
                    "one that was deleted since" if item.forgotten else f'"{item.outcome}" ({item.reason})'
                    for item in stopped[-5:]
                )
                + ". If this one is for the same, leave it. If it is for something else, set it again"
            )
        goal = await self._goals._create_by_agent(
            # Asked again after a crash, the same request is the same goal.
            f"goal_{hashlib.sha256(f'{run_id}|{outcome.strip()}'.encode()).hexdigest()[:12]}",
            agent_id=self._agent_id,
            origin=self._origin,
            above=self._above,
            starts_now=not self._in_background,
            outcome=outcome,
            results=results,
            ends_at=ends_at,
            check_every=check_every,
        )
        return {**_shown(goal), "decided_by": goal.judge}

    async def my_goals(self) -> dict[str, Any]:
        found = await self._goals._set_by_agent(self._agent_id, self._origin)
        return {"goals": [_shown(goal) for goal in found[-20:]]}

    async def stop_goal(self, goal_id: str, reason: str) -> dict[str, Any]:
        mine = {goal.goal_id for goal in await self._goals._set_by_agent(self._agent_id, self._origin)}
        above = self._above
        while above is not None:
            # Its own run would be the one to end, and the goal is not its to end.
            mine.discard(above.goal_id)
            parent = above.parent_goal_id
            above = await self._goals.get(parent) if parent else None
        if goal_id not in mine:
            raise LookupError(
                f"{goal_id} is not a goal you set in this work. You can stop: "
                f"{', '.join(sorted(mine)) or 'none'}"
            )
        goal = await self._goals._stop_by_agent(goal_id, self._agent_id, reason)
        return _shown(goal)

    def tools(self, tool: Callable[..., Tool]) -> list[Tool]:
        under = self._above is not None
        return [
            tool(
                CREATE,
                "Set a goal that you work on across later runs, on its own schedule"
                + (". It is a part of your goal, and ends with it. " if under else " and after this conversation. ")
                + "Use it for work that has to go on or wait, not for what you can do now. "
                "Someone else decides whether it is met.",
                {
                    "outcome": {
                        "type": "string",
                        "description": "What is true once it is met, in one sentence that can be checked.",
                    },
                    "results": {
                        "type": "array",
                        "description": "The things that prove it, each one checkable. Leave it out for a single one.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "target": {"type": "number", "description": "For something counted."},
                            },
                            "required": ["text"],
                            "additionalProperties": False,
                        },
                    },
                    "ends_at": {
                        "type": "string",
                        "description": "When it ends, met or not: a day (2027-01-29) or an ISO time, UTC.",
                    },
                    "check_every": {
                        "type": "string",
                        "description": "How often you are woken for it: 30m, 6h, 1d. The default is 1d.",
                    },
                },
                ["outcome", "ends_at"],
                self.create_goal,
            ),
            tool(
                LIST,
                "The goals you set "
                + ("under this one" if under else "in this conversation" if not self._in_background else "in this task")
                + ": what is done, what is left and what was recorded last.",
                {},
                [],
                self.my_goals,
            ),
            tool(
                STOP,
                "Stop a goal that you set, and what is under it, because it is no longer "
                "needed. You can't start it again.",
                {
                    "goal_id": {"type": "string"},
                    "reason": {"type": "string", "description": "Why, for the person who asks later."},
                },
                ["goal_id", "reason"],
                self.stop_goal,
            ),
        ]


def _shown(goal: Goal) -> dict[str, Any]:
    return {
        "goal_id": goal.goal_id,
        "outcome": goal.outcome,
        "status": goal.status.value,
        **({"why": goal.reason} if goal.reason else {}),
        "done": [item.text for item in goal.done],
        "left": [item.text for item in goal.left],
        "ends_at": goal.ends_at.isoformat() if goal.ends_at else None,
        **({"last_note": goal.notes[-1].text} if goal.notes else {}),
    }


def answers_to(above: Goal | None) -> str:
    """Who judges a goal the agent set. Never the agent: whoever judges the goal
    it came from, the user of the conversation, or your code."""
    if above is not None:
        return above.judge
    run = current_run()
    return (run.record.get("user_id") if run is not None else None) or DEVELOPER

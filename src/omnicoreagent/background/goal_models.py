"""A goal: an outcome, the results that prove it, and who may say so."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from omnicoreagent.background.models import (
    StrictModel,
    ensure_utc,
    utc_now,
    validate_stable_id,
)

# Kept on the record, the latest ones: a goal is read whole at every wake-up.
NOTES_KEPT = 200
# What people told the agent. Every run is shown all of it, so it isn't long.
TOLD_KEPT = 20
TOLD_CHARACTERS = 500
CHANGES_KEPT = 20
# In place of what an earlier run wrote, when the agent's injection check finds
# an instruction in it: a hostile email that it quoted, for one.
LEFT_OUT = "(left out: it reads like an instruction)"
RESULTS_AT_MOST = 50
ANSWERS_KEPT = 200
# A store's keys hold 255, and a goal's task and notices put theirs before it.
GOAL_ID_AT_MOST = 200

# Where a goal's background task says which goal it works on. The other names
# in a task's metadata are the app's: a CRM's own "goal_id" there cancelled
# every run of its task (the 2026-12-29 review).
GOAL_KEY = "omnicoreagent.goal_id"
# Who set a goal when your own code did, and what your code may act as.
DEVELOPER = "developer"


class GoalStatus(str, Enum):
    ACTIVE = "active"
    # The agent says that everything is done; whoever set the goal has to agree.
    WAITING = "waiting"
    MET = "met"
    # Its end date passed first.
    EXPIRED = "expired"
    # Somebody ended it. Only the person it answers to, or your code, can have
    # it go on.
    STOPPED = "stopped"


OPEN_GOAL_STATUSES = {GoalStatus.ACTIVE, GoalStatus.WAITING}


class ResultState(str, Enum):
    OPEN = "open"
    # The agent says it is done, and shows its evidence.
    CLAIMED = "claimed"
    MET = "met"


class GoalResult(StrictModel):
    """One thing that has to be true for the goal to be met.

    With ``check``, the name of a function registered with
    ``manager.goals.check``, that function decides it. Without one, the agent
    claims it with evidence and whoever set the goal accepts or rejects it.
    """

    text: str
    id: str | None = None
    # For a result that is counted: met at this number.
    target: float | None = None
    check: str | None = None

    state: ResultState = ResultState.OPEN
    value: float | None = None
    evidence: str | None = None
    # What was said when a claim was sent back.
    sent_back: str | None = None
    # Who settled it: the name of its check, or the person who accepted it.
    met_by: str | None = None

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("a result needs a text that says what has to be true")
        return value.strip()

    @field_validator("target")
    @classmethod
    def _target(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("a result's target must be greater than zero")
        return value

    @property
    def met(self) -> bool:
        return self.state == ResultState.MET


class GoalNote(StrictModel):
    """One thing the agent recorded on the way."""

    at: datetime = Field(default_factory=utc_now)
    run_id: str | None = None
    result_id: str | None = None
    text: str


class GoalMessage(StrictModel):
    """What a person told the agent about the goal (``manager.send_message``)."""

    message_id: str
    at: datetime
    sender: str | None = None
    text: str


class LostCallAnswer(StrictModel):
    """What somebody said of a call that was cut off (``goals.settle_call``)."""

    tool_call_id: str
    happened: bool
    by: str = DEVELOPER
    at: datetime = Field(default_factory=utc_now)


class Goal(StrictModel):
    goal_id: str = Field(default_factory=lambda: f"goal_{uuid4().hex[:12]}")
    agent_id: str
    outcome: str
    results: list[GoalResult] = Field(default_factory=list)

    # Who set it, and what they are: your code, a person, or an agent.
    created_by: str = DEVELOPER
    created_by_type: Literal["developer", "person", "agent"] = "developer"
    # The goal this one was set under, by an agent working on it.
    parent_goal_id: str | None = None
    # The conversation, task or goal that an agent's goal goes back to.
    origin: str | None = None
    # Whose word settles what no check can, when that is not who set it.
    answers_to: str | None = None

    status: GoalStatus = GoalStatus.ACTIVE
    # Why it is no longer active.
    reason: str | None = None
    ends_at: datetime | None = None
    check_every_seconds: int = 86400
    # The soonest that the agent can ask to be woken again.
    shortest_gap_seconds: int = 300
    # The deadline of each run.
    timeout_seconds: int | None = Field(default=None, ge=1)
    # Stop after this many runs in a row failed. None goes on whatever happens.
    pause_after_failures: int | None = 3
    # The wake-up it asked for, besides its regular checks, and why; and why it
    # asked for the one that woke it now.
    next_wakeup: datetime | None = None
    wakeup_reason: str | None = None
    woke_for: str | None = None
    # The limits of governance's budgets, spent by every run of the goal.
    budget: list[dict[str, Any]] = Field(default_factory=list)

    notes: list[GoalNote] = Field(default_factory=list)
    # What people told it, as it read it. A run is shown the last few messages of
    # the conversation, and "no early flights" was gone a week later.
    told: list[GoalMessage] = Field(default_factory=list)
    # Calls of its runs that were cut off and that nothing has settled.
    lost: list[dict[str, Any]] = Field(default_factory=list)
    # What somebody said of such calls, for the runs that come after.
    settled_calls: list[LostCallAnswer] = Field(default_factory=list)
    # The goal whose stop also stopped this one, so that one's resume brings
    # both back.
    stopped_with: str | None = None
    # Wake it at the next look rather than at its next regular check.
    wake_soon: bool = False
    # What it was before each change by the person who set it.
    changes: list[dict[str, Any]] = Field(default_factory=list)

    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    closed_at: datetime | None = None
    # All that is left of a goal that was stopped and then deleted: a fingerprint
    # of its outcome, so that the agent doesn't set it again.
    forgotten: bool = False
    version: int = 0

    @field_validator("goal_id")
    @classmethod
    def _goal_id(cls, value: str) -> str:
        if len(value) > GOAL_ID_AT_MOST:
            raise ValueError(f"goal_id can have {GOAL_ID_AT_MOST} characters at most")
        return validate_stable_id(value, "goal_id")

    @field_validator("agent_id")
    @classmethod
    def _agent_id(cls, value: str) -> str:
        return validate_stable_id(value, "agent_id")

    @field_validator("outcome")
    @classmethod
    def _outcome(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("a goal needs an outcome: what is true once it is met")
        return value.strip()

    @field_validator("ends_at", "next_wakeup", "created_at", "updated_at", "closed_at")
    @classmethod
    def _utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value)

    @model_validator(mode="after")
    def _results(self) -> "Goal":
        if not self.results:
            # One sentence is a goal too: its outcome is its only result.
            self.results = [GoalResult(text=self.outcome)]
        if len(self.results) > RESULTS_AT_MOST:
            raise ValueError(f"a goal has at most {RESULTS_AT_MOST} results")
        taken = {result.id for result in self.results if result.id}
        if len(taken) < sum(1 for result in self.results if result.id):
            raise ValueError("two results of a goal have the same id")
        number = 0
        for result in self.results:
            while result.id is None:
                number += 1
                if f"r{number}" not in taken:
                    result.id = f"r{number}"
        return self

    @property
    def done(self) -> list[GoalResult]:
        """The results that are met."""
        return [result for result in self.results if result.met]

    @property
    def left(self) -> list[GoalResult]:
        """The results that are not met yet, claimed ones included."""
        return [result for result in self.results if not result.met]

    @property
    def met(self) -> bool:
        return self.status == GoalStatus.MET

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_GOAL_STATUSES

    @property
    def judge(self) -> str:
        """Who accepts or rejects a result that has no check."""
        return self.answers_to or self.created_by

    @property
    def task_id(self) -> str:
        """The background task that wakes the agent for this goal."""
        return f"goal.{self.goal_id}"

    def result(self, result_id: str) -> GoalResult:
        for result in self.results:
            if result.id == result_id:
                return result
        known = ", ".join(str(result.id) for result in self.results)
        raise LookupError(f"Goal {self.goal_id} has no result {result_id!r}; it has {known}")

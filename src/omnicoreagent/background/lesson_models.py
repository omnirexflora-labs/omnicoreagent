"""A lesson an agent learned, and the book that keeps an agent's lessons."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import Field

from omnicoreagent.background.models import StrictModel, utc_now
from omnicoreagent.core.skills.lessons import LearnedSkill

# What a book holds at most. It is read when a run starts, so it stays small.
PAST_KEPT = 200
LESSONS_KEPT = 100
SCORES_KEPT = 1000
# How many lessons an agent may use at once: the first line of each is in every prompt.
IN_USE_AT_MOST = 30
# How many versions of one lesson are kept to go back to.
VERSIONS_KEPT = 3
# A lesson is words, and few of them.
NAME_AT_MOST = 64
DESCRIPTION_AT_MOST = 300
INSTRUCTIONS_AT_MOST = 4000


class LessonStatus(str, Enum):
    # Waits for its test, or is being tested.
    TESTING = "testing"
    # The test says it helps; a person has to agree.
    WAITING = "waiting"
    # In use, from the next run on. The latest version kept is the one used.
    KEPT = "kept"
    # The test found it no clearly better, or couldn't be finished.
    NOT_BETTER = "not_better"
    # A person said no.
    REJECTED = "rejected"
    # It was in use, and was taken back.
    UNDONE = "undone"


class Lesson(StrictModel):
    lesson_id: str = Field(default_factory=lambda: f"lesson_{uuid4().hex[:12]}")
    agent_id: str
    name: str
    # Counted for each name. Undoing one brings back the one before it.
    version: int = 1
    # When it applies, and what to do then.
    description: str
    instructions: str
    status: LessonStatus = LessonStatus.TESTING
    created_at: datetime = Field(default_factory=utc_now)
    # "agent", or whoever offered it.
    created_by: str = "agent"
    # The runs it was taken from.
    came_from: list[str] = Field(default_factory=list)
    # What the test found, in words, and how right the work was without it and with it.
    why: str | None = None
    without: float | None = None
    with_it: float | None = None
    practice_runs: int = 0
    cost_usd: float | None = None
    # What was tried so far: a test that was cut off goes on from here.
    tried: list[dict[str, Any]] = Field(default_factory=list)
    # The agent it was tried on, as a digest. Another agent's results aren't its own.
    tried_on: str | None = None
    # The test was carried out to its end.
    tested: bool = False
    kept_at: datetime | None = None
    # With how many real runs it was last compared with the ones before it.
    looked_after: int = 0
    # Who said yes or no, or undid it, when, and why.
    decided_by: str | None = None
    decided_at: datetime | None = None
    reason: str | None = None

    @property
    def key(self) -> str:
        """As the runs that had it name it."""
        return f"{self.name}@{self.version}"

    def as_skill(self) -> LearnedSkill:
        return LearnedSkill(self.name, self.description, self.instructions, self.version)


class PastWork(StrictModel):
    """A finished run of the agent, and whether it was right. No word of what
    anybody wrote: that stays on the run's record, and goes with it."""

    run_id: str
    ended_at: datetime = Field(default_factory=utc_now)
    # From 0 to 1, as ``measure`` said; None when it couldn't say.
    score: float | None = None
    # The lessons it had, as ``name@version``.
    lessons: list[str] = Field(default_factory=list)
    # The agent has looked at it for a lesson, and it isn't shown it again.
    studied: bool = False


class LessonBook(StrictModel):
    """Everything about one agent's learning, saved as one."""

    agent_id: str
    lessons: list[Lesson] = Field(default_factory=list)
    past: list[PastWork] = Field(default_factory=list)
    # How runs without a new lesson went in practice, for the next test.
    scores: dict[str, list[float] | None] = Field(default_factory=dict)
    # Nobody looks for a new lesson before this.
    next_look_at: datetime = Field(default_factory=utc_now)
    # When it last looked for one, and what came of it.
    looked_at: datetime | None = None
    found: str | None = None
    # One worker at a time tests or looks for a lesson. Another one goes on with it
    # after this time: the first one died.
    busy_by: str | None = None
    busy_until: datetime | None = None
    version: int = 0

    def in_use(self) -> list[Lesson]:
        latest: dict[str, Lesson] = {}
        for lesson in self.lessons:
            if lesson.status == LessonStatus.KEPT and (
                lesson.name not in latest or lesson.version > latest[lesson.name].version
            ):
                latest[lesson.name] = lesson
        return list(latest.values())

    def trim(self) -> None:
        self.past = self.past[-PAST_KEPT:]
        for name in list(self.scores)[: max(0, len(self.scores) - SCORES_KEPT)]:
            del self.scores[name]
        # The versions that newer ones replaced: a few to go back to.
        versions: dict[str, list[Lesson]] = {}
        for lesson in self.lessons:
            if lesson.status == LessonStatus.KEPT:
                versions.setdefault(lesson.name, []).append(lesson)
        old = {item.lesson_id for kept in versions.values() for item in sorted(kept, key=lambda i: i.version)[:-VERSIONS_KEPT]}
        self.lessons = [item for item in self.lessons if item.lesson_id not in old]
        over = len(self.lessons) - LESSONS_KEPT
        if over > 0:
            settled = {LessonStatus.NOT_BETTER, LessonStatus.REJECTED, LessonStatus.UNDONE}
            drop = {item.lesson_id for item in [i for i in self.lessons if i.status in settled][:over]}
            self.lessons = [item for item in self.lessons if item.lesson_id not in drop]


class LastLook(StrictModel):
    """When an agent last looked for a lesson, and what came of it."""

    at: datetime
    found: str


class Undone(StrictModel):
    """What came of an undo: what is used now, and which runs had the lesson."""

    lesson: Lesson
    # The version that is in use again, if there was one before.
    back_to: Lesson | None = None
    # The latest runs that had it. What they did stays done.
    runs: list[str] = Field(default_factory=list)

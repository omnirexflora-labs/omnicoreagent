"""What a run is told about the larger work it belongs to.

A background task or a goal is worked on over many runs. The background worker
knows what an earlier run left behind; the agent's run is where it matters. The
worker puts it here, and the run takes it when it starts.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass
class WorkContext:
    """The work one run is part of."""

    # Calls of earlier runs whose outcome was lost and that nothing has settled
    # since (core/tools/uncertain_repeat.py, ``unsettled_calls``). None: this
    # work does not remember its runs.
    carried: list[dict[str, Any]] | None = None
    # Tools this run has besides the agent's own (note_progress, for a goal).
    tools: list[Any] = field(default_factory=list)
    # Limits this run spends against besides the policy's:
    # ``{"goal_id": ..., "limits": [...]}``, one for each goal it is part of.
    budgets: list[dict[str, Any]] = field(default_factory=list)
    # How many messages of the session's history the run starts from. None is
    # all of what the memory settings give.
    history_messages: int | None = None
    # Awaited before each tool call, with whether that tool only reads. It returns
    # if the run may go on, and otherwise ends it: a run somebody stopped starts
    # nothing more.
    before_a_call: Callable[[bool], Awaitable[None]] | None = None
    # Messages sent to this work, taken at each step boundary: ``take()`` gives
    # them, and ``arrived(ids)`` says that the run's record has them.
    messages: Any = None
    # The question without what the agent itself said in earlier runs (its notes,
    # its last answer). This is what the injection check reads: the runtime puts
    # the rest in, and has checked each piece. A note that quoted a hostile email
    # got every later run refused, and its goal stopped (2026-12-29).
    asked: str | None = None
    # Who the work is for, when that is a person: the one a goal answers to.
    user_id: str | None = None
    # The run goes on after a wait. When its record says that it is over,
    # somebody else went on with it, and it isn't started again.
    goes_on: bool = False


_handed_over: ContextVar[WorkContext | None] = ContextVar(
    "omnicoreagent_work_context", default=None
)


@contextmanager
def working_on(work: WorkContext | None) -> Iterator[None]:
    """Hand ``work`` to the run started inside this block."""
    token = _handed_over.set(work)
    try:
        yield
    finally:
        _handed_over.reset(token)


def take_work() -> WorkContext | None:
    """The work handed to the run that is starting. Taken once: a worker that
    run starts is a run of its own, with a record of its own."""
    work = _handed_over.get()
    if work is not None:
        _handed_over.set(None)
    return work


def only_goes_on() -> bool:
    """Whether the run about to start may only continue one that waited."""
    work = _handed_over.get()
    return work is not None and work.goes_on

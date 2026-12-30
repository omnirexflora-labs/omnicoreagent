"""How right the agent's runs were, as the developer's function says, soon after each.

A run is noted when it ends, and judged after its answer was given. It stays in the
list until its score is saved, so nothing is lost while a store is away, and what was
judged once isn't judged again for that: the function may cost money. One agent's
trouble holds up no other, and one run's no other run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextvars
from dataclasses import dataclass, field
import threading
import time
from typing import Any

from omnicoreagent.background.lesson_models import PastWork
from omnicoreagent.core.logging import logger

# Runs that wait to be judged or saved. Beyond these the oldest are left out.
WAITING_AT_MOST = 5000
# So many are saved together, and so many are judged at once.
_TOGETHER, _AT_ONCE = 20, 5
# How often a run is judged when the function fails on it.
JUDGE_TRIES = 5
READ_TRIES = 100
# When something failed, it is tried again after so long.
AGAIN_AFTER_SECONDS = 150.0


@dataclass(eq=False)
class EndedRun:
    agent_id: str
    run_id: str
    lessons: list[str] = field(default_factory=list)
    tries: int = 0
    reads: int = 0
    # Not before this (monotonic seconds).
    after: float = 0.0
    # Judged, and not saved yet. ``work`` is None when there is nothing to save.
    judged: bool = False
    work: PastWork | None = None


class CannotRead(Exception):
    """The run's record can't be read just now. That is no fault of the function, and it
    is tried for some hours: the memory may come back."""


class Judging:
    def __init__(
        self, judge: Callable[[EndedRun], Awaitable[PastWork | None]],
        save: Callable[[str, list[PastWork]], Awaitable[None]],
    ) -> None:
        self._judge, self._save = judge, save
        self.waiting: list[EndedRun] = []
        self._task: asyncio.Task | None = None
        self._lock: tuple[Any, asyncio.Lock] | None = None
        # The worker's event loop, while there is one.
        self.home: asyncio.AbstractEventLoop | None = None
        self._change = threading.Lock()

    def note(self, run: EndedRun) -> None:
        # One that is tried again under its ID ends twice: the last end counts.
        with self._change:
            others = [item for item in self.waiting if (item.agent_id, item.run_id) != (run.agent_id, run.run_id)]
            self.waiting = [*others, run][-WAITING_AT_MOST:]
        self.soon()

    def soon(self) -> None:
        """Have somebody at work on it, in the worker's event loop where there is one: an
        app can have a loop for each request, and what that one does ends with it."""
        if (where := self._elsewhere()) is not None:
            where.call_soon_threadsafe(self._begin)
        else:
            self._begin()

    def _elsewhere(self) -> asyncio.AbstractEventLoop | None:
        """The loop this is done in, if that is alive and isn't the one we are in."""
        at_work = self._task.get_loop() if self._task is not None and not self._task.done() else None
        where = next((loop for loop in (self.home, at_work) if loop is not None and loop.is_running()), None)
        return None if where is asyncio.get_running_loop() else where

    def _begin(self) -> None:
        # A task of a loop that ended does nothing any more, and never says so.
        if self.waiting and (self._task is None or self._task.done() or not self._task.get_loop().is_running()):
            # In no context: what judges a run is no part of it, or of its budget.
            self._task = asyncio.create_task(self._go_on(), context=contextvars.Context())

    async def _go_on(self) -> None:
        while not await self.run():
            await asyncio.sleep(min(5.0, AGAIN_AFTER_SECONDS))

    async def close(self, seconds: float) -> None:
        """Judge what is left, if that is quick."""
        task, self._task, self.home = self._task, None, None
        try:
            if self.waiting:
                await asyncio.wait_for(self.run(everything=True), seconds)
        except TimeoutError:
            logger.warning(f"{len(self.waiting)} runs that ended weren't judged before the shutdown")
        if task is None or not task.get_loop().is_running():
            return
        if task.get_loop() is asyncio.get_running_loop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            task.get_loop().call_soon_threadsafe(task.cancel)

    async def run(self, *, everything: bool = False) -> bool:
        """Judge and save what is due, or ``everything`` once. True: nothing is left."""
        if (where := self._elsewhere()) is not None:
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self.run(everything=everything), where))
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock[0] is not loop:
            self._lock = loop, asyncio.Lock()
        async with self._lock[1]:
            seen: set[EndedRun] = set()
            while due := [
                item for item in self.waiting if item not in seen and (everything or item.after <= time.monotonic())
            ][:_TOGETHER]:
                seen.update(due)
                for agent_id in dict.fromkeys(item.agent_id for item in due):
                    await self._these(agent_id, [item for item in due if item.agent_id == agent_id])
        return not self.waiting

    async def _these(self, agent_id: str, runs: list[EndedRun]) -> None:
        room = asyncio.Semaphore(_AT_ONCE)

        async def judged(run: EndedRun) -> None:
            async with room:
                try:
                    run.work, run.judged = await self._judge(run), True
                except CannotRead as exc:
                    logger.warning(f"Run {run.run_id} can't be read, so it is judged later: {exc}")
                    run.reads, run.after = run.reads + 1, time.monotonic() + AGAIN_AFTER_SECONDS
                    run.judged = run.reads >= READ_TRIES
                except Exception as exc:  # noqa: BLE001 - the developer's own function
                    logger.warning(f"measure failed on run {run.run_id}: {type(exc).__name__}: {exc}")
                    run.tries, run.after = run.tries + 1, time.monotonic() + AGAIN_AFTER_SECONDS
                    # After a few tries nothing is noted of it.
                    run.judged = run.tries >= JUDGE_TRIES

        await asyncio.gather(*(judged(run) for run in runs if not run.judged))
        done = [run for run in runs if run.judged]
        try:
            if work := [run.work for run in done if run.work is not None]:
                await self._save(agent_id, work)
        except Exception as exc:  # noqa: BLE001 - later, then; the scores stay
            logger.warning(f"Could not save how runs of {agent_id} went: {type(exc).__name__}: {exc}")
            for run in done:
                run.after = time.monotonic() + AGAIN_AFTER_SECONDS
            return
        with self._change:
            over = set(done)
            self.waiting = [run for run in self.waiting if run not in over]

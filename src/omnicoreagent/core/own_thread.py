"""Call a function that an app gave us: a goal's check, a tool's check, ``on_attention``.

Whatever it does, the runtime goes on. A plain function gets a thread of its own:
Python's shared pool has a handful, and one that never comes back is gone for
good. A goal's check that hung used one up twice a run: after eight, the worker, the
notices and every SQL store stood still (a review, 2026-12-30).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable
import contextvars
import inspect
import threading
from typing import Any

# Calls nobody waits for any more and that still haven't come back, by key.
_hanging: dict[Hashable, set[object]] = {}


async def call_theirs(
    function: Callable[..., Any], *args: Any, seconds: float,
    key: Hashable = None, may_hang: int = 1, **kwargs: Any,
) -> Any:
    """What ``function`` returns, within ``seconds``. Anything that goes wrong in
    it is an ordinary exception here. Once ``may_hang`` calls with this ``key``
    hang, it isn't called again until one of them is back."""
    return await asyncio.wait_for(
        _call(id(function) if key is None else key, may_hang, function, args, kwargs), seconds
    )


async def _call(key: Hashable, may_hang: int, function: Callable, args: tuple, kwargs: dict) -> Any:
    try:
        if inspect.iscoroutinefunction(function):
            return await asyncio.create_task(_awaits(function(*args, **kwargs)))
        if len(_hanging.get(key, ())) >= may_hang:
            raise TimeoutError("an earlier call of it still hangs")
        answer = await _in_its_own_thread(key, function, args, kwargs)
        # ``lambda item: notify(item)`` with an async ``notify``, or an object
        # with an async ``__call__``: unawaited, it told nobody and read as done.
        return await asyncio.create_task(_awaits(answer)) if inspect.isawaitable(answer) else answer
    except (Exception, GeneratorExit, KeyboardInterrupt):
        raise
    except BaseException as exc:
        if isinstance(exc, asyncio.CancelledError) and asyncio.current_task().cancelling():
            raise  # we were cancelled, or its time is up
        # Its own helper was cancelled, or it asked the program to end. Let
        # through, the first read as a shutdown, and the run was queued again and
        # again without an end (a review, 2026-12-30).
        raise RuntimeError(_said(exc)) from exc


async def _awaits(theirs: Any) -> Any:
    """In a task of its own. A check with an ``asyncio.TaskGroup`` in it left the
    worker's task counted as being cancelled, and the next run that was cancelled
    from inside ended the worker for good (a review, 2026-12-30)."""
    try:
        return await theirs
    except (Exception, asyncio.CancelledError, GeneratorExit, KeyboardInterrupt):
        raise
    except BaseException as exc:  # out of a task, it would end the event loop
        raise RuntimeError(_said(exc)) from exc


def _said(exc: BaseException) -> str:
    return f"it raised {type(exc).__name__} {exc}".rstrip()


async def _in_its_own_thread(key: Hashable, function: Callable, args: tuple, kwargs: dict) -> Any:
    loop = asyncio.get_running_loop()
    answer = loop.create_future()
    context = contextvars.copy_context()
    this, over = object(), threading.Event()

    def tell(set_it: Callable[[Any], None], value: Any) -> None:
        if not answer.done():  # nobody waits any more
            set_it(value)

    def run() -> None:
        try:
            outcome = answer.set_result, context.run(function, *args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - it is raised where it is awaited.
            if not isinstance(exc, Exception) or isinstance(exc, StopIteration):
                # These mean something else to whoever awaits them.
                exc = RuntimeError(_said(exc))
            outcome = answer.set_exception, exc
        over.set()
        hanging = _hanging.get(key)
        if hanging is not None:
            hanging.discard(this)
            if not hanging:
                _hanging.pop(key, None)
        try:
            loop.call_soon_threadsafe(tell, *outcome)
        except RuntimeError:
            pass  # the loop has ended

    # A daemon: it doesn't keep the program from ending.
    threading.Thread(target=run, name=getattr(function, "__name__", "theirs"), daemon=True).start()
    try:
        return await answer
    except asyncio.CancelledError:
        if not over.is_set():
            hanging = _hanging.setdefault(key, set())
            hanging.add(this)
            if over.is_set():  # it came back in this moment
                hanging.discard(this)
        raise

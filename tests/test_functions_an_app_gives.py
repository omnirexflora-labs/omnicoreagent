"""Whatever a function of the app does, the runtime goes on (a review, 2026-12-30)."""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass
import sys
import threading
import time

import pytest

from omnicoreagent.core.own_thread import _hanging, call_theirs


async def _helper_cancelled():
    helper = asyncio.create_task(asyncio.sleep(9))
    helper.cancel()
    await helper


def _raises(error):
    def function():
        raise error

    return function


class _Panic(BaseException):
    pass


async def _panics():
    raise _Panic


async def _exits():
    sys.exit(3)


@dataclass
class _AtLeast:
    count: int

    def __call__(self, seen):
        return seen >= self.count


class _Notifies:
    async def __call__(self, seen):
        await asyncio.sleep(0)
        return f"told of {seen}"


@pytest.mark.asyncio
async def test_a_callable_object_and_a_lambda_around_a_coroutine_work():
    assert await call_theirs(_AtLeast(3), 4, seconds=5) is True  # a dataclass has no hash
    assert await call_theirs(_Notifies(), 4, seconds=5) == "told of 4"
    assert await call_theirs(lambda seen: _Notifies()(seen), 4, seconds=5) == "told of 4"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "function", [
        lambda: next(iter([])), lambda: sys.exit(3), _raises(asyncio.CancelledError()), _raises(ValueError("no")),
        _raises(_Panic()), _helper_cancelled, _panics, _exits, lambda: _helper_cancelled(),
    ],
)
async def test_what_it_raises_is_an_ordinary_error(function):
    began = time.monotonic()
    with pytest.raises((RuntimeError, ValueError)):
        await call_theirs(function, seconds=5)
    assert time.monotonic() - began < 1
    assert not asyncio.current_task().cancelling()


@pytest.mark.asyncio
async def test_it_sees_the_context_and_its_arguments():
    who = contextvars.ContextVar("who")
    who.set("ada")
    assert await call_theirs(lambda a, b: (who.get(), a, b), 1, b=2, seconds=5) == ("ada", 1, 2)


@pytest.mark.asyncio
async def test_one_that_hangs_is_not_called_again_until_it_is_back():
    back, calls = threading.Event(), []

    def hangs():
        calls.append(1)
        back.wait()
        return "back"

    for _ in range(4):
        with pytest.raises(TimeoutError):
            await call_theirs(hangs, seconds=0.05, may_hang=2)
    assert len(calls) == 2
    back.set()
    await asyncio.sleep(0.05)
    assert await call_theirs(hangs, seconds=5, may_hang=2) == "back"
    assert id(hangs) not in _hanging


@pytest.mark.asyncio
async def test_whoever_waits_can_still_be_cancelled():
    async def forever():
        await asyncio.sleep(30)

    back = threading.Event()
    for function in (forever, back.wait):
        waiting = asyncio.create_task(call_theirs(function, seconds=20))
        await asyncio.sleep(0.05)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    back.set()

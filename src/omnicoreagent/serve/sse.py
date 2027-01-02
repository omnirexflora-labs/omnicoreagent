"""
OmniServe SSE (Server-Sent Events) Utilities.

Provides utilities for streaming telemetry events via SSE.
"""

import asyncio
from collections import deque
import contextlib
import json
from dataclasses import dataclass
from inspect import isawaitable, signature
from typing import TYPE_CHECKING, Any, AsyncGenerator, Awaitable, Callable
from uuid import uuid4

from omnicoreagent.core.logging import logger
from omnicoreagent.core.runtime.deadline import run_with_timeout

from .serialization import normalize_event, normalize_run_result
from .state import get_agent_name
from .telemetry import (
    accepts_keyword,
    build_run_kwargs,
    finish_serve_trace,
    start_serve_trace,
)

if TYPE_CHECKING:
    from omnicoreagent.core.runtime.omnicore_agent import OmniCoreAgent as AgentType
else:
    AgentType = Any

_SSE_EVENT_QUEUE_SIZE = 1000
_SEEN_EVENT_ID_LIMIT = 10_000
_EVENT_REPLAY_TIMEOUT_SECONDS = 10
_TASK_CANCEL_TIMEOUT_SECONDS = 2


@dataclass
class _EventStreamFailure:
    error: Exception


class _SeenEvents:
    """Suppress duplicate SSE events with bounded memory.

    Store events arrive in stream-cursor order, so a high-water mark is
    enough for them. Events without a cursor fall back to a bounded window of
    recent event IDs.
    """

    def __init__(self, max_ids: int = _SEEN_EVENT_ID_LIMIT) -> None:
        self._high_water: int | None = None
        self._ids: set[str] = set()
        self._order: deque[str] = deque()
        self._max_ids = max_ids

    def first_time(self, event_data: dict[str, Any]) -> bool:
        cursor = _cursor_value(event_data.get("stream_cursor"))
        if cursor is not None:
            if self._high_water is not None and cursor <= self._high_water:
                return False
            self._high_water = cursor
            return True
        event_id = event_data.get("event_id")
        if event_id is None:
            return True
        event_id = str(event_id)
        if event_id in self._ids:
            return False
        self._ids.add(event_id)
        self._order.append(event_id)
        if len(self._order) > self._max_ids:
            self._ids.discard(self._order.popleft())
        return True


def _cursor_value(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _public_error(agent: AgentType, error: BaseException) -> str:
    """Keep exception text behind the same public privacy boundary as results,
    with the runtime's credentials taken out."""
    from omnicoreagent.core.credentials import scrub_credentials

    message = scrub_credentials(str(error))
    privacy_filter = getattr(agent, "privacy_filter", None)
    if privacy_filter is not None:
        return privacy_filter.redact_text(message, boundary="public")
    return message


async def run_side_effects(agent: AgentType, run_id: str | None) -> list[dict] | None:
    """What a run that ended badly already did, from its record.

    The non-idempotent calls that completed or have an unknown outcome (see
    ``side_effects`` in ``core.runs``), or None when there are none or the
    record cannot be read. A client that sees ``timeout`` or ``error`` and
    starts a new run instead of resuming could repeat them (the support desk
    chaos run, 2026-10-07: a refund, then a deadline).
    """
    if not run_id:
        return None
    try:
        record = await agent.get_run(run_id)
    except Exception:  # noqa: BLE001 - the response is still sent without it.
        return None
    found = record.get("side_effects") if isinstance(record, dict) else None
    return list(found) if isinstance(found, list) and found else None


def format_sse_event(event_type: str, data: dict) -> str:
    """
    Format data as an SSE event string.

    Args:
        event_type: The event type (e.g., 'message', 'tool_call', 'complete')
        data: The event data to send

    Returns:
        SSE-formatted string
    """
    json_data = json.dumps(data, default=str)
    stream_id = data.get("stream_cursor") or data.get("event_id")
    id_line = f"id: {stream_id}\n" if stream_id is not None else ""
    return f"event: {event_type}\n{id_line}data: {json_data}\n\n"


def _normalize_event_for_sse(event: Any, session_id: str) -> tuple[str, dict[str, Any]]:
    """Normalize a telemetry event and attach the serving session boundary."""
    event_data = normalize_event(event)
    event_data["session_id"] = session_id
    metadata = event_data.get("metadata") or {}
    if isinstance(metadata, dict):
        for key in ("run_id", "task_id", "agent_id", "workflow_id"):
            if metadata.get(key) is not None:
                event_data.setdefault(key, metadata[key])

    event_type = event_data.get("event_type") or event_data.get("type", "event")
    if hasattr(event_type, "value"):
        event_type = event_type.value
    event_data.setdefault("type", str(event_type))

    return str(event_type), event_data


def _event_matches_run(event_data: dict[str, Any], run_id: str | None) -> bool:
    if run_id is None:
        return True
    return event_data.get("run_id") == run_id


async def _pump_session_events(
    agent: AgentType,
    session_id: str,
    queue: asyncio.Queue[Any],
    cursor: str | None,
    run_id: str | None = None,
) -> None:
    """Forward live telemetry events into a local queue for the SSE generator.

    The pump waits for queue space instead of declaring overflow: a slow client
    is bounded by the store's own subscriber buffer, which reports overflow
    explicitly when live traffic outruns it.
    """
    try:
        async for event in _stream_telemetry_after(agent, session_id, cursor, run_id):
            await queue.put(event)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error(f"OmniServe SSE: Event stream unavailable: {exc}")
        await _put_stream_item(queue, _EventStreamFailure(exc))


async def _put_stream_item(queue: asyncio.Queue[Any], item: Any) -> bool:
    try:
        queue.put_nowait(item)
        return True
    except asyncio.QueueFull:
        overflow = _EventStreamFailure(RuntimeError("SSE event queue overflow"))
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        await queue.put(overflow)
        return False


async def _get_telemetry_stream_cursor(
    agent: AgentType,
    session_id: str,
    run_id: str | None = None,
) -> str | None:
    cursor_method = getattr(agent, "get_telemetry_stream_cursor", None)
    if callable(cursor_method):
        result = cursor_method(session_id=session_id, run_id=run_id)
        if isawaitable(result):
            return await result
        return result

    return None


async def _stream_telemetry_after(
    agent: AgentType,
    session_id: str,
    cursor: str | None,
    run_id: str | None = None,
) -> AsyncGenerator[Any, None]:
    stream_after_method = getattr(agent, "stream_telemetry_after", None)
    if callable(stream_after_method):
        async for event in stream_after_method(
            cursor=cursor,
            session_id=session_id,
            run_id=run_id,
        ):
            yield event
        return

    return


async def _get_telemetry_events_after_cursor(
    agent: AgentType,
    session_id: str,
    cursor: str | None,
    run_id: str | None = None,
) -> list[Any]:
    events_after_method = getattr(agent, "get_telemetry_events_after", None)
    if callable(events_after_method):
        result = events_after_method(
            cursor=cursor, session_id=session_id, run_id=run_id
        )
        if isawaitable(result):
            return await result
        return result

    return []


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(
            asyncio.gather(task, return_exceptions=True),
            timeout=_TASK_CANCEL_TIMEOUT_SECONDS,
        )


async def _run_agent_with_timeout(
    agent: AgentType,
    query: str,
    session_id: str,
    timeout_seconds: int | None,
    run_id: str,
    on_event: Any = None,
    user_id: str | None = None,
) -> Any:
    kwargs = build_run_kwargs(agent, session_id=session_id, run_id=run_id, user_id=user_id)
    if on_event is not None and accepts_keyword(signature(agent.run), "on_event"):
        kwargs["on_event"] = on_event
    # A deadline marks the agent trace as timed out, not cancelled.
    return await run_with_timeout(agent.run(query, **kwargs), timeout_seconds)


async def _drain_event_queue(
    queue: asyncio.Queue[Any],
    session_id: str,
    seen: _SeenEvents | None = None,
    run_id: str | None = None,
) -> AsyncGenerator[str, None]:
    while True:
        try:
            event = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if isinstance(event, _EventStreamFailure):
            raise event.error
        event_type, event_data = _normalize_event_for_sse(event, session_id)
        if not _event_matches_run(event_data, run_id):
            continue
        if seen is not None and not seen.first_time(event_data):
            continue
        yield format_sse_event(event_type, event_data)


async def run_agent_stream(
    agent: AgentType,
    query: str,
    session_id: str,
    *,
    timeout_seconds: int | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    user_id: str | None = None,
) -> AsyncGenerator[str, None]:
    """
    Run the agent and stream live telemetry events plus the final result via SSE.

    Args:
        agent: The OmniCoreAgent instance to run
        query: The user query
        session_id: Session ID for the conversation
        user_id: Who the run is for, when the server knows
        is_disconnected: The request's check; when the client has gone, the
            run is cancelled. Waiting for the server to close this generator
            left an abandoned run going, forever with no request timeout (the
            0.5.0rc4 gate).

    Yields:
        SSE-formatted event strings
    """
    yield format_sse_event("session", {"session_id": session_id, "status": "started"})

    event_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=_SSE_EVENT_QUEUE_SIZE)
    pump_task: asyncio.Task[Any] | None = None
    run_task: asyncio.Task[Any] | None = None
    next_event_task: asyncio.Task[Any] | None = None
    gone_task: asyncio.Task[Any] | None = None
    closer: _TraceCloser | None = None
    seen = _SeenEvents()
    run_id = f"run_{uuid4().hex}"
    serve_trace = None

    try:
        serve_trace = await start_serve_trace(
            agent,
            method="POST",
            path="/run",
            session_id=session_id,
            run_id=run_id,
            query=query,
            streaming=True,
        )
        closer = _TraceCloser(serve_trace)
        cursor = await _get_telemetry_stream_cursor(agent, session_id, run_id)
        pump_task = asyncio.create_task(
            _pump_session_events(agent, session_id, event_queue, cursor, run_id)
        )
        run_task = asyncio.create_task(
            _run_agent_with_timeout(
                agent, query, session_id, timeout_seconds, run_id, event_queue.put, user_id
            )
        )

        if is_disconnected is not None:
            # Its own task, not the stream's: a stream paused at a `yield`
            # when the client left was never resumed, so nothing inside it
            # ran and the request trace stayed running (the 0.5.0rc6 gate).
            async def when_gone() -> None:
                await _until_disconnected(is_disconnected)
                logger.info(f"OmniServe SSE: client left; cancelling run {run_id}")
                for task in (run_task, pump_task):
                    if not task.done():
                        task.cancel()
                await closer.close(
                    status="cancelled",
                    error={"type": "CancelledError", "message": "SSE client disconnected"},
                )

            gone_task = _spawn(when_gone())

        while True:
            if next_event_task is None:
                next_event_task = asyncio.create_task(event_queue.get())

            done, _ = await asyncio.wait(
                {run_task, next_event_task, *([gone_task] if gone_task else [])},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if gone_task is not None and gone_task in done:
                return  # the watcher cancelled the run and ended its trace

            if run_task in done:
                response = await run_task

                if next_event_task in done:
                    event = next_event_task.result()
                    next_event_task = None
                    if isinstance(event, _EventStreamFailure):
                        raise event.error
                    event_type, event_data = _normalize_event_for_sse(
                        event,
                        session_id,
                    )
                    if _event_matches_run(event_data, run_id) and seen.first_time(
                        event_data
                    ):
                        yield format_sse_event(event_type, event_data)
                else:
                    await _cancel_task(next_event_task)
                    next_event_task = None

                try:
                    events_after_cursor = await asyncio.wait_for(
                        _get_telemetry_events_after_cursor(
                            agent, session_id, cursor, run_id
                        ),
                        timeout=_EVENT_REPLAY_TIMEOUT_SECONDS,
                    )
                except Exception as exc:
                    logger.error(f"OmniServe SSE: Event catch-up error: {exc}")
                    events_after_cursor = []
                    yield format_sse_event(
                        "error",
                        {
                            "error": _public_error(agent, exc),
                            "session_id": session_id,
                            "run_id": run_id,
                        },
                    )

                for event in events_after_cursor:
                    event_type, event_data = _normalize_event_for_sse(
                        event,
                        session_id,
                    )
                    if not _event_matches_run(event_data, run_id):
                        continue
                    if not seen.first_time(event_data):
                        continue
                    yield format_sse_event(event_type, event_data)

                async for event_chunk in _drain_event_queue(
                    event_queue,
                    session_id,
                    seen,
                    run_id,
                ):
                    yield event_chunk

                normalized = normalize_run_result(
                    response,
                    agent_name=get_agent_name(agent),
                    privacy_filter=getattr(agent, "privacy_filter", None),
                )
                complete_payload = {
                    "session_id": session_id,
                    **normalized,
                }
                complete_payload["run_id"] = normalized.get("run_id") or run_id
                if normalized.get("status") == "error":
                    found = await run_side_effects(agent, complete_payload["run_id"])
                    if found:
                        complete_payload["side_effects"] = found

                from .routes.runs import serve_trace_status

                await finish_serve_trace(
                    serve_trace,
                    status=serve_trace_status(normalized.get("status", "success")),
                    output={
                        "status": normalized.get("status"),
                        "agent_trace_id": complete_payload.get("trace_id"),
                    },
                )
                serve_trace = None
                closer.done = True
                yield format_sse_event(
                    "complete",
                    complete_payload,
                )
                break

            if next_event_task in done:
                event = next_event_task.result()
                next_event_task = None
                if isinstance(event, _EventStreamFailure):
                    raise event.error
                event_type, event_data = _normalize_event_for_sse(event, session_id)
                if not _event_matches_run(event_data, run_id):
                    continue
                if not seen.first_time(event_data):
                    continue
                yield format_sse_event(event_type, event_data)
                continue

    except asyncio.TimeoutError:
        logger.error(f"OmniServe SSE: Agent run timed out after {timeout_seconds}s")
        await finish_serve_trace(
            serve_trace,
            status="timeout",
            error={"type": "TimeoutError", "message": "Request timed out"},
        )
        serve_trace = None
        if closer is not None:
            closer.done = True
        found = await run_side_effects(agent, run_id)
        yield format_sse_event(
            "error",
            {
                "error": "Request timed out",
                "session_id": session_id,
                "run_id": run_id,
                **({"side_effects": found} if found else {}),
            },
        )

    except Exception as e:
        logger.error(f"OmniServe SSE: Agent run error: {e}")
        await finish_serve_trace(
            serve_trace,
            status="failed",
            error={"type": e.__class__.__name__, "message": str(e)},
        )
        serve_trace = None
        if closer is not None:
            closer.done = True
        found = await run_side_effects(agent, run_id)
        yield format_sse_event(
            "error",
            {
                "error": _public_error(agent, e),
                "session_id": session_id,
                "run_id": run_id,
                **({"side_effects": found} if found else {}),
            },
        )
    finally:
        # Cancel first, synchronously: when the client goes, the server
        # cancels this generator, and that cancellation hits the first await
        # below; the run cancelled after it never was, and carried on to the
        # end (the 0.5.0rc5 gate).
        for task in (run_task, pump_task, next_event_task):
            if task is not None and not task.done():
                task.cancel()
        if gone_task is not None and not gone_task.done() and (closer is None or not closer.done):
            gone_task.cancel()  # still only waiting for the client
        if closer is not None and serve_trace is not None and not closer.done:
            # In its own task: inside the stream's cancelled scope every await
            # is interrupted, and the finish never ran (the 0.5.0rc6 gate).
            _spawn(closer.close(
                status="cancelled",
                error={"type": "CancelledError", "message": "SSE stream closed"},
            ))
        closed = False
        cleanups = [_cancel_task(t) for t in (next_event_task, run_task, pump_task)]
        for cleanup in cleanups:
            try:
                await cleanup
            except asyncio.CancelledError:
                closed = True  # each step still gets its turn
            except Exception as exc:
                # A stream finalized late (its telemetry context gone) must
                # not skip the steps after it (the 0.5.0rc5 gate).
                logger.debug(f"OmniServe SSE: cleanup step failed: {exc}")
        if closed:
            raise asyncio.CancelledError

    yield format_sse_event("session", {"session_id": session_id, "status": "ended"})


class _TraceCloser:
    """Ends a request's trace once, whoever gets there first: the stream,
    or the watcher when the client leaves."""

    def __init__(self, trace: Any) -> None:
        self.trace = trace
        self.done = trace is None

    async def close(self, **outcome: Any) -> None:
        if self.done:
            return
        self.done = True
        try:
            await finish_serve_trace(self.trace, **outcome)
        except Exception as exc:
            logger.debug(f"OmniServe SSE: could not end the request trace: {exc}")


# Tasks that must outlive the stream that started them (a strong reference,
# so they are not collected before they finish).
_DETACHED: set[asyncio.Task[Any]] = set()


def _spawn(coroutine: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(coroutine)
    _DETACHED.add(task)
    task.add_done_callback(_DETACHED.discard)
    return task


async def _until_disconnected(is_disconnected: Callable[[], Awaitable[bool]]) -> None:
    while not await is_disconnected():
        await asyncio.sleep(0.5)


# A stream says something at least this often. A run inside a slow tool call, and a
# session where nothing happens, sent nothing for minutes, and what stands between a
# client and a server (a mobile network, a load balancer) drops such a connection.
# For ``POST /run`` that cancels the run.
KEEP_ALIVE_SECONDS = 15.0


async def keep_alive(
    stream: AsyncGenerator[str, None], every: float | None = None
) -> AsyncGenerator[str, None]:
    """``stream``, with an SSE comment whenever it has been silent for a while.

    A client ignores a line that begins with a colon; that is in the standard."""
    every = KEEP_ALIVE_SECONDS if every is None else every
    said: asyncio.Queue[str | _EventStreamFailure | None] = asyncio.Queue(maxsize=1)

    async def read() -> None:
        # All of it in one task: a trace that began in one and ended in another
        # could not be closed.
        try:
            async with contextlib.aclosing(stream):
                async for item in stream:
                    await said.put(item)
        except Exception as exc:
            await said.put(_EventStreamFailure(exc))
        await said.put(None)

    reader = asyncio.create_task(read(), name="omniserve-sse-read")
    upcoming: asyncio.Task[Any] | None = None
    try:
        while True:
            upcoming = upcoming or asyncio.ensure_future(said.get())
            done, _ = await asyncio.wait({upcoming}, timeout=every)
            if not done:
                yield ": keep-alive\n\n"
                continue
            item, upcoming = upcoming.result(), None
            if item is None:
                return
            if isinstance(item, _EventStreamFailure):
                raise item.error
            yield item
    finally:
        if upcoming is not None:
            upcoming.cancel()
        await _cancel_task(reader)


async def stream_session_events(
    agent: AgentType,
    session_id: str,
    run_id: str | None = None,
    cursor: str | None = None,
    stopping: asyncio.Event | None = None,
) -> AsyncGenerator[str, None]:
    """
    Replay stored telemetry events, then stream live session telemetry via SSE.

    The live subscriber starts from a snapshot of the current stream position
    before historical replay begins, so no event can fall between the replay
    and the live stream. The replay covers the client's cursor up to that
    snapshot; the live pump covers everything after it, so a large backlog is
    never pushed through the live queue.

    Args:
        agent: The agent
        session_id: Session ID to stream events for
        run_id: Optional run ID to isolate one run inside a shared session
        stopping: Set when the server begins to stop. The stream then ends. One
            open follower kept the server from exiting until Docker killed it
            (the self-hosting review, 2027-01-02)

    Yields:
        SSE-formatted event strings
    """
    yield format_sse_event(
        "session", {"session_id": session_id, "run_id": run_id, "status": "streaming"}
    )

    event_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=_SSE_EVENT_QUEUE_SIZE)
    pump_task: asyncio.Task[Any] | None = None
    seen = _SeenEvents()

    try:
        live_cursor = await _get_telemetry_stream_cursor(agent, session_id, run_id)
        if live_cursor is None:
            # Without a position snapshot the live stream must start from the
            # client's cursor; duplicate suppression covers the overlap.
            live_cursor = cursor
        pump_task = asyncio.create_task(
            _pump_session_events(
                agent, session_id, event_queue, live_cursor, run_id
            )
        )

        try:
            replay_events = await asyncio.wait_for(
                _get_telemetry_events_after_cursor(
                    agent, session_id, cursor, run_id
                ),
                timeout=_EVENT_REPLAY_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.error(f"OmniServe SSE: Event replay error: {exc}")
            replay_events = []
            yield format_sse_event(
                "error",
                {
                    "error": _public_error(agent, exc),
                    "session_id": session_id,
                    "run_id": run_id,
                },
            )

        for event in replay_events:
            event_type, event_data = _normalize_event_for_sse(event, session_id)
            if not _event_matches_run(event_data, run_id):
                continue
            if not seen.first_time(event_data):
                continue
            yield format_sse_event(event_type, event_data)

        while True:
            if event_queue.empty() and (
                pump_task.done() or (stopping is not None and stopping.is_set())
            ):
                break
            try:
                event = await asyncio.wait_for(event_queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                if pump_task.done():
                    break
                continue
            if isinstance(event, _EventStreamFailure):
                raise event.error

            event_type, event_data = _normalize_event_for_sse(event, session_id)
            if not _event_matches_run(event_data, run_id):
                continue
            if not seen.first_time(event_data):
                continue
            yield format_sse_event(event_type, event_data)
    except Exception as e:
        logger.error(f"OmniServe SSE: Event replay error: {e}")
        yield format_sse_event(
            "error",
            {
                "error": _public_error(agent, e),
                "session_id": session_id,
                "run_id": run_id,
            },
        )
    finally:
        await _cancel_task(pump_task)

    yield format_sse_event(
        "session", {"session_id": session_id, "run_id": run_id, "status": "ended"}
    )

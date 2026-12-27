"""Async Redis Streams trigger with consumer groups, reclaim, retries, and DLQ.

Requires the optional ``events`` extra (``pip install "omnicoreagent[events]"``)
unless an already-constructed async Redis client is injected directly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import inspect
import os
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from omnicoreagent._optional import load_optional
from omnicoreagent.core.logging import logger
from omnicoreagent.events.models import (
    DeadLetterRecord,
    EventEnvelope,
    PermanentEventError,
    TriggerConfig,
)

EventHandler = Callable[[EventEnvelope, str], Any]

DEFAULT_STREAM_PREFIX = "omnicoreagent:events"
DEFAULT_DLQ_PREFIX = "omnicoreagent:events:dlq"
DEFAULT_GROUP_PREFIX = "omnicoreagent:group"
DEFAULT_RETRY_PREFIX = "omnicoreagent:events:retries"
# How long a consumer waits before it asks a Redis that failed again.
RECONNECT_FIRST_SECONDS = 0.5
RECONNECT_MAX_SECONDS = 30.0


def _load_redis_asyncio():
    def _import():
        from redis import asyncio as aioredis

        return aioredis

    return load_optional("RedisStreamTrigger", "events", _import)


def _decode_field(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _extract_raw_data(fields: dict[Any, Any]) -> str | None:
    if "data" in fields:
        return _decode_field(fields["data"])
    if b"data" in fields:
        return _decode_field(fields[b"data"])
    return None


@dataclass
class SubscriptionHandle:
    """Live handle returned by ``RedisStreamTrigger.subscribe``."""

    topic: str
    stream: str
    group: str
    dlq_stream: str
    retry_key: str
    config: TriggerConfig
    _tasks: list[asyncio.Task[Any]] = field(default_factory=list, repr=False)


class RedisStreamTrigger:
    """Consume events from Redis Streams with consumer groups and dead-letter queues.

    Messages are published as JSON-encoded ``EventEnvelope`` payloads on
    ``{stream_prefix}:{topic}``. Consumers pull batches via ``XREADGROUP``,
    acknowledge once the handler succeeds, and rely on a per-group reclaim loop
    (``XPENDING`` + ``XCLAIM``) to retry transient failures up to
    ``config.max_retries`` before routing poison or exhausted entries to
    ``{dlq_prefix}:{group}``.
    """

    def __init__(
        self,
        redis_url: str | None = None,
        *,
        client: Any = None,
        stream_prefix: str = DEFAULT_STREAM_PREFIX,
        dlq_prefix: str = DEFAULT_DLQ_PREFIX,
        group_prefix: str = DEFAULT_GROUP_PREFIX,
        retry_prefix: str = DEFAULT_RETRY_PREFIX,
        default_maxlen: int = 10_000,
    ) -> None:
        self.redis_url = redis_url or os.environ.get("REDIS_URL", "redis://localhost:6379")
        self.stream_prefix = stream_prefix
        self.dlq_prefix = dlq_prefix
        self.group_prefix = group_prefix
        self.retry_prefix = retry_prefix
        self.default_maxlen = default_maxlen

        self._client = client
        self._owns_client = client is None
        self._connect_lock = asyncio.Lock()
        self._running = False
        self._subscriptions: dict[str, SubscriptionHandle] = {}
        self._in_flight: dict[str, set[str]] = {}
        self._in_flight_tasks: set[asyncio.Task[Any]] = set()
        self._semaphores: dict[str, asyncio.Semaphore] = {}

    async def __aenter__(self) -> "RedisStreamTrigger":
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    def stream_name(self, topic: str) -> str:
        return f"{self.stream_prefix}:{topic}"

    def dlq_stream_name(self, group: str) -> str:
        return f"{self.dlq_prefix}:{group}"

    def retry_hash_key(self, group: str) -> str:
        return f"{self.retry_prefix}:{group}"

    async def connect(self) -> Any:
        """Establish or return the async Redis client."""
        async with self._connect_lock:
            if self._client is None:
                aioredis = _load_redis_asyncio()
                self._client = aioredis.from_url(self.redis_url, decode_responses=True)
                self._owns_client = True
            return self._client

    async def publish(
        self,
        event: EventEnvelope | dict[str, Any],
        *,
        maxlen: int | None = None,
    ) -> str:
        """Publish an ``EventEnvelope`` to its topic stream and return its entry id."""
        envelope = (
            event
            if isinstance(event, EventEnvelope)
            else EventEnvelope.model_validate(event)
        )
        client = await self.connect()
        stream = self.stream_name(envelope.topic)
        entry_id = await client.xadd(
            stream,
            {"data": envelope.model_dump_json()},
            maxlen=maxlen if maxlen is not None else self.default_maxlen,
            approximate=True,
        )
        return _decode_field(entry_id) or ""

    async def subscribe(
        self,
        topic: str,
        handler: EventHandler,
        *,
        group: str | None = None,
        consumer: str | None = None,
        config: TriggerConfig | None = None,
    ) -> SubscriptionHandle:
        """Subscribe a handler to ``topic`` using a Redis Streams consumer group."""
        cfg = config or TriggerConfig()
        clean_topic = topic.strip()
        if not clean_topic:
            raise ValueError("topic must be a non-empty string")
        resolved_group = group or f"{self.group_prefix}:{clean_topic}"
        if resolved_group in self._subscriptions:
            raise ValueError(f"Already subscribed with consumer group: {resolved_group}")

        client = await self.connect()
        stream = self.stream_name(clean_topic)
        dlq_stream = self.dlq_stream_name(resolved_group)
        retry_key = self.retry_hash_key(resolved_group)
        consumer_base = consumer or f"consumer-{uuid4().hex[:8]}"

        try:
            await client.xgroup_create(stream, resolved_group, id=cfg.start_id, mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise

        self._running = True
        self._in_flight.setdefault(resolved_group, set())
        self._semaphores[resolved_group] = asyncio.Semaphore(cfg.max_in_flight)

        handle = SubscriptionHandle(
            topic=clean_topic,
            stream=stream,
            group=resolved_group,
            dlq_stream=dlq_stream,
            retry_key=retry_key,
            config=cfg,
        )
        for index in range(cfg.consumer_count):
            consumer_name = f"{consumer_base}-{index + 1}"
            handle._tasks.append(
                asyncio.create_task(
                    self._consume_loop(handle, consumer_name, handler),
                    name=f"omnicoreagent-events-consume:{resolved_group}:{index + 1}",
                )
            )
        handle._tasks.append(
            asyncio.create_task(
                self._reclaim_loop(handle, f"{consumer_base}-reclaim", handler),
                name=f"omnicoreagent-events-reclaim:{resolved_group}",
            )
        )
        self._subscriptions[resolved_group] = handle
        return handle

    async def read_dlq(self, group: str, *, count: int = 100) -> list[DeadLetterRecord]:
        """Read dead-letter records for ``group`` in arrival order."""
        client = await self.connect()
        dlq_stream = self.dlq_stream_name(group)
        entries = await client.xrange(dlq_stream, "-", "+", count=count)
        records: list[DeadLetterRecord] = []
        for _, fields in entries:
            raw = _extract_raw_data(fields)
            if raw is not None:
                records.append(DeadLetterRecord.model_validate_json(raw))
        return records

    async def close(self) -> None:
        """Stop all consumer and reclaim loops, wait for in-flight tasks, and close Redis."""
        self._running = False
        tasks: list[asyncio.Task[Any]] = []
        for handle in list(self._subscriptions.values()):
            tasks.extend(handle._tasks)
        tasks.extend(list(self._in_flight_tasks))
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._subscriptions.clear()
        self._in_flight.clear()
        self._in_flight_tasks.clear()
        self._semaphores.clear()

        if self._client is not None and self._owns_client:
            closer = getattr(self._client, "aclose", None) or getattr(
                self._client, "close", None
            )
            if callable(closer):
                res = closer()
                if inspect.isawaitable(res):
                    await res
            self._client = None

    async def _consume_loop(
        self,
        handle: SubscriptionHandle,
        consumer_name: str,
        handler: EventHandler,
    ) -> None:
        client = await self.connect()
        semaphore = self._semaphores[handle.group]
        delay = RECONNECT_FIRST_SECONDS
        try:
            while self._running:
                try:
                    entries = await client.xreadgroup(
                        groupname=handle.group,
                        consumername=consumer_name,
                        streams={handle.stream: ">"},
                        count=handle.config.batch_size,
                        block=handle.config.block_ms,
                    )
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    if not self._running:
                        break
                    # Redis restarted or dropped the connection. The client
                    # connects again on its next command, so keep asking: this
                    # loop used to stop here for good, and events piled up
                    # unread with nothing to show for it.
                    logger.warning(
                        f"[RedisStreamTrigger] reading {handle.stream} failed, "
                        f"trying again in {delay:g} s: {exc}"
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, RECONNECT_MAX_SECONDS)
                    if "nogroup" in str(exc).lower():
                        await self._restore_group(handle)
                    continue
                delay = RECONNECT_FIRST_SECONDS

                if not entries:
                    continue

                for _, messages in entries:
                    for raw_entry_id, fields in messages:
                        entry_id = _decode_field(raw_entry_id) or ""
                        await semaphore.acquire()
                        self._in_flight[handle.group].add(entry_id)
                        task = asyncio.create_task(
                            self._dispatch_initial(handle, entry_id, fields, handler)
                        )
                        self._in_flight_tasks.add(task)
                        task.add_done_callback(self._in_flight_tasks.discard)
        except asyncio.CancelledError:
            pass

    async def _restore_group(self, handle: SubscriptionHandle) -> None:
        """Create the consumer group again after Redis lost it (a restart
        without persistence).

        A stream that is gone too is new, so everything published to it from
        now on is unread and the group starts at its beginning. One that is
        still there may hold events this group already handled, so the group
        starts where the subscription was told to (``start_id``).
        """
        try:
            client = await self.connect()
            fresh = not await client.exists(handle.stream)
            await client.xgroup_create(
                handle.stream,
                handle.group,
                id="0" if fresh else handle.config.start_id,
                mkstream=True,
            )
            logger.warning(
                f"[RedisStreamTrigger] Redis had lost the consumer group {handle.group}; "
                "it was created again"
            )
        except Exception as exc:  # noqa: BLE001 - another consumer did it, or the next read tries again.
            logger.debug(f"[RedisStreamTrigger] could not restore {handle.group}: {exc}")

    async def _dispatch_initial(
        self,
        handle: SubscriptionHandle,
        entry_id: str,
        fields: dict[Any, Any],
        handler: EventHandler,
    ) -> None:
        semaphore = self._semaphores.get(handle.group)
        try:
            await self._handle_entry(
                handle=handle,
                entry_id=entry_id,
                fields=fields,
                handler=handler,
                retry_count=0,
            )
        finally:
            if handle.group in self._in_flight:
                self._in_flight[handle.group].discard(entry_id)
            if semaphore is not None:
                semaphore.release()

    async def _reclaim_loop(
        self,
        handle: SubscriptionHandle,
        consumer_name: str,
        handler: EventHandler,
    ) -> None:
        client = await self.connect()
        try:
            while self._running:
                await asyncio.sleep(handle.config.reclaim_interval_seconds)
                if not self._running:
                    break
                try:
                    pending = await client.xpending_range(
                        handle.stream, handle.group, "-", "+", count=50
                    )
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    # The consume loop restores a lost group and says so.
                    logger.debug(
                        f"[RedisStreamTrigger] xpending_range failed for {handle.group}: {exc}"
                    )
                    continue

                for item in pending:
                    entry_id, idle_ms = _parse_pending_entry(item)
                    if not entry_id or idle_ms < handle.config.reclaim_idle_ms:
                        continue
                    if entry_id in self._in_flight.get(handle.group, ()):
                        continue

                    try:
                        claimed = await client.xclaim(
                            handle.stream,
                            handle.group,
                            consumer_name,
                            min_idle_time=handle.config.reclaim_idle_ms,
                            message_ids=[entry_id],
                        )
                    except Exception as exc:
                        logger.debug(
                            f"[RedisStreamTrigger] xclaim failed for {entry_id}: {exc}"
                        )
                        continue

                    for raw_claimed_id, fields in claimed:
                        claimed_id = _decode_field(raw_claimed_id) or ""
                        self._in_flight.setdefault(handle.group, set()).add(claimed_id)
                        try:
                            retry_count = int(
                                await client.hincrby(handle.retry_key, claimed_id, 1)
                            )
                            await client.expire(
                                handle.retry_key, handle.config.retry_ttl_seconds
                            )
                            if retry_count > handle.config.max_retries:
                                event_dict, raw_payload = _try_parse_event_for_dlq(fields)
                                await self._send_to_dlq(
                                    handle=handle,
                                    entry_id=claimed_id,
                                    error=(
                                        f"Max retries ({handle.config.max_retries}) "
                                        "exceeded after transient dispatch failures"
                                    ),
                                    retry_count=retry_count - 1,
                                    permanent=False,
                                    event=event_dict,
                                    raw_payload=raw_payload,
                                )
                                await client.xack(handle.stream, handle.group, claimed_id)
                                await client.hdel(handle.retry_key, claimed_id)
                            else:
                                await self._handle_entry(
                                    handle=handle,
                                    entry_id=claimed_id,
                                    fields=fields,
                                    handler=handler,
                                    retry_count=retry_count,
                                )
                        finally:
                            if handle.group in self._in_flight:
                                self._in_flight[handle.group].discard(claimed_id)
        except asyncio.CancelledError:
            pass

    async def _handle_entry(
        self,
        *,
        handle: SubscriptionHandle,
        entry_id: str,
        fields: dict[Any, Any],
        handler: EventHandler,
        retry_count: int,
    ) -> None:
        client = await self.connect()
        raw_data = _extract_raw_data(fields)
        if raw_data is None:
            await self._send_to_dlq(
                handle=handle,
                entry_id=entry_id,
                error="Stream entry is missing required 'data' field",
                retry_count=retry_count,
                permanent=True,
                raw_payload=None,
            )
            await client.xack(handle.stream, handle.group, entry_id)
            await client.hdel(handle.retry_key, entry_id)
            return

        try:
            envelope = EventEnvelope.model_validate_json(raw_data)
        except (ValidationError, ValueError) as exc:
            await self._send_to_dlq(
                handle=handle,
                entry_id=entry_id,
                error=f"Invalid EventEnvelope payload: {exc}",
                retry_count=retry_count,
                permanent=True,
                raw_payload=raw_data,
            )
            await client.xack(handle.stream, handle.group, entry_id)
            await client.hdel(handle.retry_key, entry_id)
            return

        if retry_count > 0:
            envelope = envelope.model_copy(
                update={"delivery_attempts": envelope.delivery_attempts + retry_count}
            )

        try:
            result = handler(envelope, entry_id)
            if inspect.isawaitable(result):
                await result
        except PermanentEventError as exc:
            await self._send_to_dlq(
                handle=handle,
                entry_id=entry_id,
                error=str(exc) or "Permanent event error",
                retry_count=retry_count,
                permanent=True,
                event=envelope.model_dump(mode="json"),
                raw_payload=raw_data,
            )
            await client.xack(handle.stream, handle.group, entry_id)
            await client.hdel(handle.retry_key, entry_id)
            return
        except Exception as exc:
            # Transient error: leave pending in the PEL so the reclaim loop retries it.
            logger.warning(
                f"[RedisStreamTrigger] transient error handling {handle.topic} "
                f"entry={entry_id} attempt={1 + retry_count}: {exc}"
            )
            return

        await client.xack(handle.stream, handle.group, entry_id)
        if retry_count > 0:
            await client.hdel(handle.retry_key, entry_id)

    async def _send_to_dlq(
        self,
        *,
        handle: SubscriptionHandle,
        entry_id: str,
        error: str,
        retry_count: int,
        permanent: bool,
        event: dict[str, Any] | None = None,
        raw_payload: str | None = None,
    ) -> None:
        client = await self.connect()
        record = DeadLetterRecord(
            topic=handle.topic,
            group=handle.group,
            stream=handle.stream,
            entry_id=entry_id,
            error=error,
            retry_count=retry_count,
            permanent=permanent,
            event=event,
            raw_payload=raw_payload,
        )
        await client.xadd(
            handle.dlq_stream,
            {"data": record.model_dump_json()},
            maxlen=self.default_maxlen,
            approximate=True,
        )


def _parse_pending_entry(item: Any) -> tuple[str | None, int]:
    if isinstance(item, dict):
        raw_id = item.get("message_id") or item.get("id")
        idle = int(item.get("time_since_delivered", 0) or 0)
        return _decode_field(raw_id), idle
    if isinstance(item, (tuple, list)) and len(item) >= 3:
        return _decode_field(item[0]), int(item[2] or 0)
    return None, 0


def _try_parse_event_for_dlq(fields: dict[Any, Any]) -> tuple[dict[str, Any] | None, str | None]:
    raw_data = _extract_raw_data(fields)
    if raw_data is None:
        return None, None
    try:
        envelope = EventEnvelope.model_validate_json(raw_data)
        return envelope.model_dump(mode="json"), raw_data
    except Exception:
        return None, raw_data

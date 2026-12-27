"""Unit tests for Unit E3: RedisStreamTrigger (consumer groups, reclaim, retries, DLQ)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from omnicoreagent.events.models import (
    EventEnvelope,
    PermanentEventError,
    TriggerConfig,
)
from omnicoreagent.events.redis_trigger import RedisStreamTrigger


class FakeAsyncRedisStreams:
    """Minimal in-memory async Redis Streams double for deterministic trigger tests."""

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.groups: dict[tuple[str, str], dict[str, Any]] = {}
        self.hashes: dict[str, dict[str, int]] = {}
        self.ttls: dict[str, int] = {}
        self._seq = 0
        self.closed = False

    async def xadd(
        self,
        name: str,
        fields: dict[str, str],
        maxlen: int | None = None,
        approximate: bool = True,
    ) -> str:
        self._seq += 1
        entry_id = f"{int(time.time() * 1000)}-{self._seq}"
        stream = self.streams.setdefault(name, [])
        stream.append((entry_id, dict(fields)))
        if maxlen is not None and len(stream) > maxlen:
            del stream[: len(stream) - maxlen]
        return entry_id

    async def xgroup_create(
        self, name: str, groupname: str, id: str = "$", mkstream: bool = False
    ) -> bool:
        key = (name, groupname)
        if key in self.groups:
            raise RuntimeError("BUSYGROUP Consumer Group name already exists")
        if mkstream:
            self.streams.setdefault(name, [])
        offset = len(self.streams.get(name, [])) if id == "$" else 0
        self.groups[key] = {
            "offset": offset,
            "pending": {},  # entry_id -> {"consumer": str, "delivered_at": float, "fields": dict}
            "acked": set(),
        }
        return True

    async def xreadgroup(
        self,
        groupname: str,
        consumername: str,
        streams: dict[str, str],
        count: int = 10,
        block: int = 100,
    ) -> list[tuple[str, list[tuple[str, dict[str, str]]]]]:
        deadline = time.monotonic() + (block / 1000.0)
        while True:
            result = []
            for stream_name, _ in streams.items():
                group = self.groups.get((stream_name, groupname))
                if group is None:
                    raise RuntimeError(f"NOGROUP No such key '{stream_name}'")
                entries = self.streams.get(stream_name, [])
                start = group["offset"]
                batch = entries[start : start + count]
                if batch:
                    group["offset"] = start + len(batch)
                    now = time.monotonic()
                    for entry_id, fields in batch:
                        group["pending"][entry_id] = {
                            "consumer": consumername,
                            "delivered_at": now,
                            "fields": fields,
                        }
                    result.append((stream_name, list(batch)))
            if result or time.monotonic() >= deadline:
                return result
            await asyncio.sleep(0.005)

    async def xack(self, name: str, groupname: str, *ids: str) -> int:
        group = self.groups[(name, groupname)]
        acked = 0
        for entry_id in ids:
            if entry_id in group["pending"]:
                del group["pending"][entry_id]
                group["acked"].add(entry_id)
                acked += 1
        return acked

    async def xpending_range(
        self, name: str, groupname: str, min: str, max: str, count: int
    ) -> list[dict[str, Any]]:
        group = self.groups[(name, groupname)]
        now = time.monotonic()
        items = []
        for entry_id, meta in list(group["pending"].items())[:count]:
            idle_ms = int((now - meta["delivered_at"]) * 1000)
            items.append(
                {
                    "message_id": entry_id,
                    "consumer": meta["consumer"],
                    "time_since_delivered": idle_ms,
                }
            )
        return items

    async def xclaim(
        self,
        name: str,
        groupname: str,
        consumername: str,
        min_idle_time: int,
        message_ids: list[str],
    ) -> list[tuple[str, dict[str, str]]]:
        group = self.groups[(name, groupname)]
        now = time.monotonic()
        claimed = []
        for entry_id in message_ids:
            meta = group["pending"].get(entry_id)
            if meta is None:
                continue
            idle_ms = int((now - meta["delivered_at"]) * 1000)
            if idle_ms >= min_idle_time:
                meta["consumer"] = consumername
                meta["delivered_at"] = now
                claimed.append((entry_id, dict(meta["fields"])))
        return claimed

    async def xrange(
        self, name: str, min: str = "-", max: str = "+", count: int | None = None
    ) -> list[tuple[str, dict[str, str]]]:
        entries = list(self.streams.get(name, []))
        return entries[:count] if count is not None else entries

    async def hincrby(self, name: str, key: str, amount: int = 1) -> int:
        bucket = self.hashes.setdefault(name, {})
        bucket[key] = bucket.get(key, 0) + amount
        return bucket[key]

    async def hdel(self, name: str, *keys: str) -> int:
        bucket = self.hashes.get(name, {})
        removed = 0
        for key in keys:
            if key in bucket:
                del bucket[key]
                removed += 1
        return removed

    async def expire(self, name: str, seconds: int) -> bool:
        self.ttls[name] = seconds
        return True

    async def aclose(self) -> None:
        self.closed = True


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


@pytest.mark.asyncio
async def test_redis_trigger_publishes_consumes_and_acks_with_full_metadata():
    redis = FakeAsyncRedisStreams()
    received: list[tuple[EventEnvelope, str]] = []

    async def handler(event: EventEnvelope, entry_id: str) -> None:
        received.append((event, entry_id))

    async with RedisStreamTrigger(client=redis) as trigger:
        sub = await trigger.subscribe(
            "incident.created",
            handler,
            group="ops-triage",
            config=TriggerConfig(block_ms=20, reclaim_interval_seconds=0.05),
        )
        entry_id = await trigger.publish(
            EventEnvelope(
                id="evt-1",
                topic="incident.created",
                payload={"service": "api", "code": 503},
                correlation_id="corr-1",
                tenant_id="tenant-alpha",
                source="datadog",
            )
        )
        await _wait_until(lambda: len(received) == 1)

        event, got_id = received[0]
        assert got_id == entry_id
        assert event.id == "evt-1"
        assert event.tenant_id == "tenant-alpha"
        assert event.correlation_id == "corr-1"
        assert event.source == "datadog"

        group_state = redis.groups[(sub.stream, sub.group)]
        await _wait_until(lambda: entry_id in group_state["acked"])
        assert group_state["pending"] == {}


@pytest.mark.asyncio
async def test_redis_trigger_routes_poison_json_immediately_to_dlq():
    redis = FakeAsyncRedisStreams()
    called = False

    async def handler(event: EventEnvelope, entry_id: str) -> None:
        nonlocal called
        called = True

    async with RedisStreamTrigger(client=redis) as trigger:
        sub = await trigger.subscribe(
            "incident.created",
            handler,
            group="ops-poison",
            config=TriggerConfig(block_ms=20, reclaim_interval_seconds=0.05),
        )
        bad_id = await redis.xadd(sub.stream, {"data": "{not valid json"})

        await _wait_until(lambda: len(redis.streams.get(sub.dlq_stream, [])) == 1)
        assert not called

        dlq_records = await trigger.read_dlq(sub.group)
        assert len(dlq_records) == 1
        assert dlq_records[0].entry_id == bad_id
        assert dlq_records[0].permanent is True
        assert dlq_records[0].raw_payload == "{not valid json"
        assert bad_id in redis.groups[(sub.stream, sub.group)]["acked"]


@pytest.mark.asyncio
async def test_redis_trigger_routes_permanent_handler_error_straight_to_dlq():
    redis = FakeAsyncRedisStreams()
    attempts = 0

    async def handler(event: EventEnvelope, entry_id: str) -> None:
        nonlocal attempts
        attempts += 1
        raise PermanentEventError("unknown task_id")

    async with RedisStreamTrigger(client=redis) as trigger:
        sub = await trigger.subscribe(
            "incident.created",
            handler,
            group="ops-perm",
            config=TriggerConfig(
                block_ms=20,
                reclaim_interval_seconds=0.02,
                reclaim_idle_ms=10,
                max_retries=3,
            ),
        )
        await trigger.publish(EventEnvelope(id="evt-perm", topic="incident.created", payload="x"))

        await _wait_until(lambda: len(redis.streams.get(sub.dlq_stream, [])) == 1)
        assert attempts == 1
        dlq = await trigger.read_dlq(sub.group)
        assert dlq[0].permanent is True
        assert "unknown task_id" in dlq[0].error
        assert dlq[0].event is not None and dlq[0].event["id"] == "evt-perm"


@pytest.mark.asyncio
async def test_redis_trigger_reclaims_transient_failures_and_dlqs_after_max_retries():
    redis = FakeAsyncRedisStreams()
    seen_attempts: list[int] = []

    async def always_failing_handler(event: EventEnvelope, entry_id: str) -> None:
        seen_attempts.append(event.delivery_attempts)
        raise RuntimeError("transient store outage")

    async with RedisStreamTrigger(client=redis) as trigger:
        sub = await trigger.subscribe(
            "incident.created",
            always_failing_handler,
            group="ops-retry",
            config=TriggerConfig(
                block_ms=20,
                reclaim_interval_seconds=0.02,
                reclaim_idle_ms=15,
                max_retries=2,
            ),
        )
        entry_id = await trigger.publish(
            EventEnvelope(id="evt-retry", topic="incident.created", payload="boom")
        )

        await _wait_until(
            lambda: len(redis.streams.get(sub.dlq_stream, [])) == 1, timeout=3.0
        )
        # 1 initial delivery + 2 reclaimed retries = 3 attempts before DLQ.
        assert seen_attempts == [1, 2, 3]
        dlq = await trigger.read_dlq(sub.group)
        assert len(dlq) == 1
        assert dlq[0].entry_id == entry_id
        assert dlq[0].permanent is False
        assert dlq[0].retry_count == 2
        assert entry_id in redis.groups[(sub.stream, sub.group)]["acked"]


@pytest.mark.asyncio
async def test_a_consumer_goes_on_after_redis_restarts(monkeypatch):
    """A dropped connection stopped the consumer for good, with one info line."""
    monkeypatch.setattr("omnicoreagent.events.redis_trigger.RECONNECT_FIRST_SECONDS", 0.02)
    redis = FakeAsyncRedisStreams()
    received: list[str] = []
    down = {"reads": 0}
    read = redis.xreadgroup

    async def flaky(*args, **kwargs):
        if down["reads"] > 0:
            down["reads"] -= 1
            raise ConnectionError("Connection closed by server.")
        return await read(*args, **kwargs)

    redis.xreadgroup = flaky

    async def handler(event: EventEnvelope, entry_id: str) -> None:
        received.append(event.id)

    async with RedisStreamTrigger(client=redis) as trigger:
        sub = await trigger.subscribe(
            "orders", handler, config=TriggerConfig(block_ms=10, reclaim_interval_seconds=0.05)
        )
        down["reads"] = 3
        await _wait_until(lambda: down["reads"] == 0)
        await trigger.publish(EventEnvelope(id="after", topic="orders", payload={}))
        await _wait_until(lambda: received == ["after"])
        assert not any(task.done() for task in sub._tasks)


@pytest.mark.asyncio
async def test_a_group_redis_lost_is_created_again_and_misses_nothing(monkeypatch):
    monkeypatch.setattr("omnicoreagent.events.redis_trigger.RECONNECT_FIRST_SECONDS", 0.02)
    redis = FakeAsyncRedisStreams()
    received: list[str] = []

    async def exists(name: str) -> int:
        return int(name in redis.streams)

    redis.exists = exists

    async def handler(event: EventEnvelope, entry_id: str) -> None:
        received.append(event.id)

    async with RedisStreamTrigger(client=redis) as trigger:
        await trigger.subscribe(
            "orders", handler, config=TriggerConfig(block_ms=10, reclaim_interval_seconds=0.05)
        )
        # A restart without persistence: nothing is left.
        redis.streams.clear()
        redis.groups.clear()
        await _wait_until(lambda: bool(redis.groups))
        await trigger.publish(EventEnvelope(id="after", topic="orders", payload={}))
        await _wait_until(lambda: received == ["after"])

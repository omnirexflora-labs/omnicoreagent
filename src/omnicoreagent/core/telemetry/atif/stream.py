"""Real-time ATIF v2.0 event stream sinks (local ``.atif-e.jsonl`` and Redis Streams).

``AtifEventStreamSink`` delegates file framing, line-1 ``meta``, resume-safe
append mode, and monotonic ``event.seq`` numbering directly to the official
``atif.EventWriter``.

``RedisAtifStreamPublisher`` publishes each ATIF v2.0 event or extension record
to a Redis Stream (default ``omnicoreagent:atif:events``) so distributed eval
runners, live trace viewers, and RL collectors can consume real-time trajectories
using standard ``XREAD`` / ``XREADGROUP`` consumers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from atif import EventWriter

DEFAULT_REDIS_ATIF_STREAM = "omnicoreagent:atif:events"


class AtifEventStreamSink:
    """Append-only crash-safe ``.atif-e.jsonl`` sink wrapping ``atif.EventWriter``."""

    def __init__(
        self,
        destination: str | Path,
        *,
        auto_seq: bool = True,
        mode: str = "a",
    ) -> None:
        self.path = Path(destination)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._writer = EventWriter(
            self.path,
            auto_seq=auto_seq,
            mode=mode,
        )

    def write(self, record: Mapping[str, Any]) -> None:
        """Write and immediately flush a single ATIF v2.0 ``EventRecord`` or ``ExtensionRecord``."""
        self._writer.write(record)

    def write_all(self, records: list[Mapping[str, Any]]) -> None:
        for record in records:
            self.write(record)

    def close(self) -> None:
        self._writer.close()

    def __enter__(self) -> AtifEventStreamSink:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class RedisAtifStreamPublisher:
    """Publish ATIF v2.0 ``EventRecord`` / ``ExtensionRecord`` payloads to Redis Streams.

    Accepts either an existing async Redis client (anything providing ``await client.xadd(...)``)
    or a ``redis_url`` string (requires ``omnicoreagent[events]`` / ``redis``).
    """

    def __init__(
        self,
        *,
        client: Any | None = None,
        redis_url: str | None = None,
        stream_key: str = DEFAULT_REDIS_ATIF_STREAM,
        maxlen: int | None = 100_000,
    ) -> None:
        if client is None and not redis_url:
            raise ValueError("RedisAtifStreamPublisher requires either client or redis_url")
        self._client = client
        self._owns_client = client is None
        self.redis_url = redis_url
        self.stream_key = stream_key
        self.maxlen = maxlen

    async def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import redis.asyncio as redis_async
        except ImportError as exc:
            raise RuntimeError(
                'Redis ATIF streaming requires the events extra: pip install "omnicoreagent[events]"'
            ) from exc
        self._client = redis_async.from_url(self.redis_url, decode_responses=True)
        return self._client

    async def publish(self, record: Mapping[str, Any]) -> str:
        """Publish a single ATIF v2.0 event or extension record via ``XADD``."""
        client = await self._ensure_client()
        record_type = str(record.get("type") or "event")
        fields: dict[str, str] = {
            "schema_version": "ATIF-v2.0",
            "type": record_type,
            "data": json.dumps(dict(record), separators=(",", ":"), ensure_ascii=False, default=str),
        }
        if record.get("session_id"):
            fields["session_id"] = str(record["session_id"])
        if record.get("trajectory_id"):
            fields["trajectory_id"] = str(record["trajectory_id"])
        event = record.get("event")
        if isinstance(event, Mapping) and event.get("event_id"):
            fields["event_id"] = str(event["event_id"])
        return str(
            await client.xadd(
                self.stream_key,
                fields,
                maxlen=self.maxlen,
                approximate=True,
            )
        )

    async def publish_all(self, records: list[Mapping[str, Any]]) -> list[str]:
        return [await self.publish(record) for record in records]

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            aclose = getattr(self._client, "aclose", None) or getattr(self._client, "close", None)
            if callable(aclose):
                result = aclose()
                if hasattr(result, "__await__"):
                    await result
            self._client = None

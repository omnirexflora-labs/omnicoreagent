"""Durable run state: what a run has done, saved as it goes.

Each run keeps a record in the memory store the application chose (in memory,
SQL, Redis, or MongoDB): its status, step, usage, trace, and the state of each
tool call. Messages are not copied; they are in the session history. A tool
call is recorded as ``started`` before it runs and ``completed`` after, so a
run that stops part-way shows exactly which calls may have had an effect.

Records are versioned: a save names the version it read, and a save from a
stale reader is refused (``RunStateConflict``), so two workers cannot both
advance one run.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import os
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from omnicoreagent.core.credentials import scrub_credentials
from omnicoreagent.core.likeness import likeness
from omnicoreagent.core.logging import logger
from omnicoreagent.core.metrics import COUNTERS
from omnicoreagent.core.practice import current_practice
from omnicoreagent.core.runtime.deadline import WORKER_GONE
from omnicoreagent.governance.hashing import arguments_digest

RUN_STATUSES = (
    "running",
    "awaiting_approval",
    "awaiting_budget",
    "interrupted",
    "completed",
    "blocked",
    "failed",
    "cancelled",
    "timeout",
    # A worker its lead's run outlived, whose own process was gone.
    "abandoned",
)

_CURRENT: ContextVar["RunTracker | None"] = ContextVar("omnicoreagent_run", default=None)


class RunStateConflict(Exception):
    """A run record changed since it was read, or already exists."""


class RunTakenError(RunStateConflict, ValueError):
    """Somebody else has this run: another process, or another caller here."""


class RunSuspended(Exception):
    """The run is waiting for a person to decide one or more approvals."""

    def __init__(self, approvals: list[dict[str, Any]]):
        super().__init__(f"Run is waiting for {len(approvals)} approval(s)")
        self.approvals = approvals


class RunInterrupted(Exception):
    """Someone asked the run to stop at its next step boundary."""


class RunRequestLost(RuntimeError):
    """A run was resumed, but the request it was started with was never stored.

    Found by the support desk chaos run (2026-10-07): a run whose first memory
    read failed was resumed without the user's message and answered a request
    nobody had recorded. Failing is the only honest outcome.
    """


class RunStateUnsupported(NotImplementedError):
    """The memory store does not keep run state."""


def current_run() -> "RunTracker | None":
    """The tracker of the run executing in this context, if any."""
    return _CURRENT.get()


@dataclass(frozen=True)
class RunContext:
    """What the code of a tool can know about the run that called it."""

    run_id: str
    session_id: str
    agent_name: str
    # Who the run is for, as your code said it (``agent.run(user_id=)``). None
    # when it said nothing. Never something the model wrote.
    user_id: str | None = None


def run_context() -> RunContext | None:
    """The run that is calling this tool, or None outside a run. A subagent's
    tools see the user of the run that delegated to it."""
    run = current_run()
    if run is None:
        return None
    return RunContext(
        run_id=run.run_id,
        session_id=run.record["session_id"],
        agent_name=run.record["agent_name"],
        user_id=run.record.get("user_id"),
    )


def supports_run_state(store: Any) -> bool:
    """Whether a memory store or router can keep run records."""
    return all(
        inspect.iscoroutinefunction(getattr(store, name, None))
        for name in ("save_run_state", "get_run_state", "list_run_states")
    )



# Kept as a session's owner is, which every store saves once and for all.
_MEMORY_NAME = "omnicoreagent.name-of-this-memory"
_NAME_WITHIN = 2.0
_NAME_AGAIN_AFTER = 60.0


async def which_memory(memory: Any) -> str:
    """A name for the memory store behind a router: the same one for every process
    that uses the same database at the same address. The database keeps a name.
    Its address alone doesn't do: two servers can each have a database of their own at
    ``localhost``, or a file at the same path, and one removed what a run of the
    other waited for. Nor does the name alone, which goes along with a copy of the
    database (two reviews, 2026-12-30). A store that can't keep a name gets one of
    this process."""
    store = getattr(memory, "memory_store", None) or memory
    known = getattr(store, "_name_of_this_memory", None)
    if isinstance(known, tuple) and time.monotonic() < known[1]:
        return known[0]
    name, until = uuid4().hex, math.inf
    if inspect.iscoroutinefunction(getattr(store, "claim_session", None)):
        try:
            async with asyncio.timeout(_NAME_WITHIN):
                name = f"{await store.claim_session(_MEMORY_NAME, name)}.{_address_of(store)}"
        except NotImplementedError:
            pass
        except Exception as exc:  # noqa: BLE001 - what is saved meanwhile stays; asked again later.
            logger.warning(f"Could not read which memory this is: {type(exc).__name__}: {exc}")
            until = time.monotonic() + _NAME_AGAIN_AFTER
    try:
        store._name_of_this_memory = (name, until)
    except AttributeError:  # one with __slots__: a new name each time, and its files stay
        pass
    return name


# The options of an address that say which database it is. The others, such as a
# timeout or the app's name, differ between two processes that share one.
_WHICH_DATABASE = ("host", "hostaddr", "port", "dbname", "database", "service", "options", "unix_socket", "odbc_connect")


def _address_of(store: Any) -> str:
    """Where a store's database is, as a digest and without who signs in to it. Read
    as the store's own client reads it. Two that differ only cost files that stay,
    and two that look the same can cost a result that a run needs: so an address that
    can't be read is taken as it stands (a review, 2026-12-30)."""
    found = {name: getattr(store, name, None) for name in ("db_url", "redis_url", "uri")}
    kind, address = next(((kind, address) for kind, address in found.items() if address), (None, None))
    if kind is None:
        return ""
    try:
        if kind == "db_url":
            from sqlalchemy.engine import make_url

            url = make_url(address)
            backend, database = url.get_backend_name(), url.database
            if backend == "sqlite" and database not in (None, "", ":memory:"):
                database = os.path.realpath(database)
            where = [backend, url.host, url.port, database, *(url.query.get(name) for name in _WHICH_DATABASE)]
        elif kind == "redis_url":
            from redis.connection import parse_url

            parts = parse_url(address)
            where = [parts.get("host"), parts.get("port"), parts.get("path"), parts.get("db") or 0]
        else:
            # The database in a MongoDB address is where one signs in.
            hosts = address.partition("://")[2].partition("?")[0].rpartition("@")[2].partition("/")[0]
            where = [hosts, getattr(store, "db_name", None)]
    except Exception:  # noqa: BLE001 - see above
        where = [address]
    where.append(getattr(store, "collection_name", None))
    return hashlib.sha256(repr([str(item) for item in where]).encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ClaimHeartbeat:
    """Keeps a claimed run's lease alive until its resume has taken over.

    A sweeper claims an orphan by writing a new owner and a fresh heartbeat,
    then the resume initializes the agent and loads the model client before
    the run's own heartbeat starts. A cold load took about 74 s against a
    default lease of 60 s, so a second sweeper found the lease lapsed and
    claimed the run again (found merging the P6 tracks, 2026-10-07). This
    refreshes the heartbeat on the claim's version until ``stop`` hands the
    latest version to the run's tracker, whose first save then continues from
    it.
    """

    def __init__(self, store: Any, record: dict[str, Any], *, lease_seconds: int) -> None:
        self.store = store
        self.run_id = record["run_id"]
        self.record = {key: value for key, value in record.items() if key != "version"}
        self.version: int = record["version"]
        self.lease_seconds = lease_seconds
        self.lost = False
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._beat(), name=f"claim-heartbeat-{self.run_id}")

    async def _beat(self) -> None:
        interval = max(self.lease_seconds / 3, 0.1)
        while True:
            await asyncio.sleep(interval)
            async with self._lock:
                self.record["heartbeat_at"] = self.record["updated_at"] = _now()
                try:
                    self.version = await self.store.save_run_state(
                        dict(self.record), expected_version=self.version
                    )
                except RunStateConflict:
                    # Another process took the run; it is theirs now.
                    self.lost = True
                    logger.warning(f"Claim on run {self.run_id} was taken by another process")
                    return
                except Exception as exc:  # noqa: BLE001 - the next beat tries again.
                    logger.warning(f"Heartbeat for claimed run {self.run_id} failed: {exc}")

    async def stop(self) -> int | None:
        """Stop beating; the version the record now has, or None if the claim
        was lost. Waits for a beat in flight, so the version is never stale."""
        async with self._lock:
            task, self._task = self._task, None
            if task is not None:
                task.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        return None if self.lost else self.version


class RunTracker:
    """Saves one run's record as the run progresses."""

    def __init__(
        self,
        store: Any,
        *,
        run_id: str,
        session_id: str,
        agent_name: str,
        agent_version: str | None = None,
        lease_seconds: int = 60,
    ) -> None:
        # Set by ``finish`` when this process stops and leaves the run to the next.
        self.let_go = False
        self.store = store
        self.run_id = run_id
        self.lease_seconds = lease_seconds
        # The session this run's saved tool results belong to. A worker has a
        # session of its own, but what it saves is its lead's to read.
        lead = current_run()
        self.artifact_session: str = lead.artifact_session if lead is not None else session_id
        # And the agent whose ``retention_days`` decides when they go.
        self.artifact_agent: str = lead.artifact_agent if lead is not None else agent_name
        # And the memory that says which runs are still in progress. Read once
        # the run is on the record (``which_memory``).
        self.artifact_memory: str | None = lead.artifact_memory if lead is not None else None
        # Awaited before each tool call, a worker's too (core/work.py).
        self.before_a_call = lead.before_a_call if lead is not None else None
        # Messages sent to the work this run is part of (core/work.py). Its
        # lead's alone: a worker would answer in its place.
        self.messages: Any = None
        # This process's claim on the run; a recovered run gets a new owner.
        self.owner = f"owner_{uuid4().hex}"
        # The owner stored when this tracker loaded the record (a resume),
        # until this tracker's first save replaces it.
        self._loaded_owner: str | None = None
        # A store (or router) without async run-state methods, such as one
        # written before durable runs, keeps working; its runs are not durable.
        self.enabled = supports_run_state(store)
        self._version: int | None = None
        self._lock = asyncio.Lock()
        # Held while a call that may repeat a lost one is decided.
        self.repeat_lock = asyncio.Lock()
        self.record: dict[str, Any] = {
            "run_id": run_id,
            "session_id": session_id,
            "agent_name": agent_name,
            "agent_version": agent_version,
            # Who the run is for. A worker's is its lead's.
            "user_id": lead.record.get("user_id") if lead is not None else None,
            # And what the goals its lead works on may still spend. A named
            # sub-agent spent as it liked: 13 model calls under a limit of 3.
            **(
                {"goal_budgets": lead.record["goal_budgets"]}
                if lead is not None and lead.record.get("goal_budgets")
                else {}
            ),
            "status": "running",
            "step": 0,
            # What the user asked, kept on the record from its first save, so a
            # resume always has it even if the message never reached the
            # session history (the store failed first).
            "request": None,
            "trace_ids": [],
            "tool_calls": [],
            "usage": {},
            # The run's own working context: the session history exactly as
            # this run loaded it, and the messages this run added. Session
            # history is shared with other requests and can be windowed or
            # summarized by them; this is not. Stored as history stores it
            # (the same privacy redaction).
            "context": {"history": None, "messages": []},
            # Approvals asked for during this run and what a person decided.
            "approvals": [],
            "error": None,
            "owner": None,
            "heartbeat_at": None,
            "lease_seconds": lease_seconds,
            "attempt": 1,
            "previous_attempts": [],
            # Written by others while the run is live: steering messages and
            # a request to stop at the next step.
            "inbox": [],
            "interrupt_requested": False,
            # Whether the run opened a sandbox (a resumed run is told it was reset).
            "sandbox_used": False,
            # Programs (run_code) paused waiting for a person, signed.
            "code_programs": {},
            "created_at": _now(),
            "updated_at": None,
        }
        if self.artifact_session != session_id:
            self.record["artifact_session"] = self.artifact_session
        if self.artifact_agent != agent_name:
            self.record["artifact_agent"] = self.artifact_agent
        if lead is not None:
            self.record["artifact_memory"] = self.artifact_memory

    @classmethod
    def from_record(
        cls, store: Any, record: dict[str, Any], *, lease_seconds: int = 60
    ) -> "RunTracker":
        """Continue a stored run (a resume or a recovery); the next save must
        match its version, so two processes cannot both take it over."""
        record = dict(record)
        tracker = cls(
            store,
            run_id=record["run_id"],
            session_id=record["session_id"],
            agent_name=record["agent_name"],
            agent_version=record.get("agent_version"),
            lease_seconds=lease_seconds,
        )
        tracker.artifact_session = record.get("artifact_session") or tracker.artifact_session
        tracker.artifact_agent = record.get("artifact_agent") or tracker.artifact_agent
        tracker.artifact_memory = record.get("artifact_memory") or tracker.artifact_memory
        tracker._version = record.pop("version")
        tracker._loaded_owner = record.get("owner")
        tracker.record = {
            "attempt": 1,
            "previous_attempts": [],
            "inbox": [],
            **record,
            "status": "running",
            "lease_seconds": lease_seconds,
            "interrupt_requested": False,
        }
        if record.get("status") == "timeout":
            # A timed-out run continued by resume() is running again: the
            # deadline's error and side-effects list described the stop, and
            # are rebuilt if it ends badly again.
            tracker.record["error"] = None
            tracker.record.pop("side_effects", None)
        return tracker

    @classmethod
    def new_attempt(
        cls, store: Any, record: dict[str, Any], *, lease_seconds: int = 60
    ) -> "RunTracker":
        """Start a finished or failed run again (a retry with the same run ID),
        keeping a summary of the earlier attempts."""
        tracker = cls.from_record(store, record, lease_seconds=lease_seconds)
        earlier = tracker.record
        tracker.record = {
            **earlier,
            "attempt": int(earlier.get("attempt") or 1) + 1,
            "previous_attempts": [
                *earlier.get("previous_attempts", []),
                {
                    "attempt": earlier.get("attempt") or 1,
                    "status": record["status"],
                    "error": earlier.get("error"),
                    "step": earlier.get("step"),
                    "trace_ids": list(earlier.get("trace_ids") or []),
                },
            ],
            "step": 0,
            "tool_calls": [],
            "approvals": [],
            "context": {"history": None, "messages": []},
            "usage": {},
            "error": None,
        }
        return tracker

    def adopt_version(self, version: int) -> None:
        """Continue from a newer version of the record that this process itself
        wrote (a claim's heartbeats), so the first save still matches it."""
        self._version = version

    async def _save(self) -> None:
        if not self.enabled:
            return
        self.record["updated_at"] = _now()
        if self.record["status"] == "running":
            self.record["owner"] = self.owner
            self.record["heartbeat_at"] = None if self.let_go else self.record["updated_at"]
        try:
            for _ in range(5):
                try:
                    self._version = await self.store.save_run_state(
                        dict(self.record), expected_version=self._version
                    )
                    return
                except RunStateConflict:
                    # Someone else wrote the record (a steering message, an
                    # interrupt). Take their fields and save again, unless the
                    # run now belongs to another process.
                    if not await self._merge_external():
                        raise
            raise RunStateConflict(f"Run {self.run_id} keeps changing; could not save")
        except RunStateUnsupported:
            # A custom memory store without run state: the run still works,
            # it is just not durable.
            self.enabled = False
            logger.debug(f"Run state not kept for {self.run_id}: the memory store has none")

    async def _merge_external(self) -> bool:
        """Merge fields other writers own into this record; False on takeover."""
        stored = await self.store.get_run_state(self.run_id)
        if self._version is None and (stored is None or stored.get("owner") != self.owner):
            return False  # creating: the record exists, nothing to merge
        # The first save was cancelled, and landed all the same. The record then
        # said "running" for a run that a deploy had stopped (a review, 2026-12-30).
        if stored is None or stored.get("owner") not in {None, self.owner, self._loaded_owner}:
            return False
        mine = {m["id"]: m for m in self.record.get("inbox", [])}
        merged = []
        for message in stored.get("inbox", []):
            own = mine.pop(message["id"], None)
            # Once delivered here, this process's copy (text removed) wins.
            merged.append(own if own is not None and own.get("delivered") else message)
        merged.extend(mine.values())
        self.record["inbox"] = merged
        self.record["interrupt_requested"] = bool(
            stored.get("interrupt_requested") or self.record.get("interrupt_requested")
        )
        self._version = stored["version"]
        return True

    async def begin_step(self, number: int) -> tuple[list[dict[str, Any]], bool]:
        """The step boundary: save the new step number, and give the messages
        that wait for this run and whether it was asked to stop. The caller adds
        the messages to the conversation, then calls ``messages_delivered``.

        The boundary was a read of the record and then a save of the step. The
        save names the version it read, and one that finds another writer
        merges their inbox and stop request before it goes on (``_save``), so
        the read told nothing the save did not: a refund run on the support
        desk made three of them for nothing (2026-10-07). A run asked to stop
        keeps its step number: it never began this one.
        """
        sent = await self._sent_to_it()
        if not self.enabled:
            await self._arrived(sent)
            return sent, False
        async with self._lock:
            previous = self.record["step"]
            self.record["step"] = number
            inbox = self.record.setdefault("inbox", [])
            known = {message["id"] for message in inbox}
            inbox += [{**message, "delivered": False} for message in sent if message["id"] not in known]
            await self._save()
            # On this run's record now, so they are read once whatever happens.
            await self._arrived(sent)
            if self.record.get("interrupt_requested"):
                self.record["step"] = previous
                return [], True
            return [dict(m) for m in self.record["inbox"] if not m.get("delivered")], False

    async def _sent_to_it(self) -> list[dict[str, Any]]:
        if self.messages is None:
            return []
        try:
            return await self.messages.take()
        except Exception as exc:  # noqa: BLE001 - they stay for the next step.
            logger.warning(f"Run {self.run_id} could not read its messages: {type(exc).__name__}: {exc}")
            return []

    async def _arrived(self, sent: list[dict[str, Any]]) -> None:
        if not sent:
            return
        try:
            await self.messages.arrived([message["id"] for message in sent])
        except Exception as exc:  # noqa: BLE001 - the record has them, and the next look sees that.
            logger.warning(f"Run {self.run_id} read messages it could not mark: {type(exc).__name__}: {exc}")

    async def already_in_history(self, message_id: str) -> dict[str, Any] | None:
        """A waiting message that the session's history holds: the process died
        after it was written there and before the record said so. Only a run
        that was picked up again can meet one."""
        if self._loaded_owner is None:
            return None
        for tries_left in (2, 1, 0):
            try:
                history = await self.store.get_messages(self.record["session_id"])
                break
            except Exception as exc:  # noqa: BLE001
                if not tries_left:
                    # The message goes in again: twice in the history does less
                    # harm than ending the run for it.
                    logger.warning(f"Run {self.run_id} could not look for a message: {type(exc).__name__}: {exc}")
                    return None
                await asyncio.sleep(0.2)
        for message in history:
            if (message.get("metadata") or {}).get("steer_id") == message_id:
                return message
        return None

    async def messages_delivered(self, message_ids: list[str], step: int) -> None:
        """Save that these messages are in the run's conversation, with the
        messages themselves (``add_message``), so they arrive once.

        They used to be marked before they were added. A process that died in
        between left a run that said it had read them, and nobody had: 2 of 147
        messages were lost in a test that killed it at random (2026-12-29)."""
        async with self._lock:
            self.record["step"] = step
            for message in self.record.get("inbox", []):
                if message["id"] in message_ids and not message.get("delivered"):
                    # The text now lives in the run's history (redacted as
                    # history is); the inbox keeps only a digest of it.
                    message["delivered"] = True
                    message["delivered_at"] = _now()
                    message["content_digest"] = arguments_digest(message.get("content"))
                    message["content"] = None
            await self._save()

    def attach_trace(self, trace_id: str | None) -> None:
        """Name this segment's trace on the record before anything is saved,
        so a run stopped before it starts still leads to its trace (the
        0.5.0rc3 gate: stopped during the warm-up, it had none)."""
        if trace_id and trace_id not in self.record["trace_ids"]:
            self.record["trace_ids"].append(trace_id)

    async def start(self, trace_id: str | None) -> None:
        async with self._lock:
            self.attach_trace(trace_id)
            await self._save()

    async def save_code_program(self, call_id: str, program: dict[str, Any] | None) -> None:
        """Keep (or drop) a paused program for a `run_code` call."""
        async with self._lock:
            programs = self.record.setdefault("code_programs", {})
            if program is None:
                programs.pop(call_id, None)
            else:
                programs[call_id] = program
            await self._save()

    async def note_sandbox(self) -> None:
        async with self._lock:
            if not self.record.get("sandbox_used"):
                self.record["sandbox_used"] = True
                await self._save()

    async def heartbeat(self) -> None:
        async with self._lock:
            await self._save()

    async def keep_alive(self) -> None:
        """Refresh the heartbeat while the run is live (runs as a task)."""
        interval = max(self.lease_seconds / 3, 0.2)
        while True:
            await asyncio.sleep(interval)
            try:
                await self.heartbeat()
            except RunStateConflict:
                # Another process took the run over; this one must not write.
                logger.warning(f"Run {self.run_id} was taken over by another process")
                return
            except Exception as exc:  # noqa: BLE001 - the next beat tries again.
                # A store that restarted or dropped a connection. Stopping
                # here left a live run looking dead, for another process to
                # take over while this one was still working on it.
                logger.warning(f"Heartbeat for run {self.run_id} failed: {exc}")

    async def step(self, number: int) -> None:
        async with self._lock:
            self.record["step"] = number
            await self._save()

    async def set_history(self, messages: list[dict[str, Any]]) -> None:
        """Keep the history this run started from (only the first load counts)."""
        async with self._lock:
            if self.record["context"]["history"] is not None:
                return
            self.record["context"]["history"] = [dict(m) for m in messages]
            await self._save()

    async def add_message(self, message: dict[str, Any]) -> None:
        """Keep a message on the record.

        A tool's result is written at once: the record keeps a completed
        call's state, not its result, so this message is the only place a
        resumed run can get it from. Every other message is followed by a
        save the contract names — the write-ahead before a tool, the next
        step, the finish — before anything can go wrong, and rides on it
        rather than rewriting the whole record on its own. (Decided with the
        maintainer: 11 saves per tool call became 8.)
        """
        async with self._lock:
            self.record["context"]["messages"].append(dict(message))
            if message.get("role") == "tool":
                await self._save()

    async def tool_started(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        provider: str | None,
        arguments: Any,
        parent_tool_call_id: str | None = None,
        idempotent: bool = False,
        server: str | None = None,
        repeat_scope: str | None = None,
    ) -> None:
        async with self._lock:
            entry = {
                "tool_call_id": tool_call_id,
                # A call made by a program (run_code) names the run_code call.
                "parent_tool_call_id": parent_tool_call_id,
                "tool_name": tool_name,
                "provider": provider,
                "server": server,
                "arguments_digest": arguments_digest(arguments),
                # Which skill script it ran, for telling whether a later call
                # repeats it.
                "repeat_scope": repeat_scope,
                # Whether the tool was idempotent when the call was made: at
                # resume this and the current flag must both say so before
                # the call runs again, so a deploy that flips the flag cannot
                # rerun an old call.
                "idempotent": bool(idempotent),
                "step": self.record["step"],
                "state": "started",
                "outcome": None,
                "started_at": _now(),
                "ended_at": None,
            }
            calls = [c for c in self.record["tool_calls"] if c["tool_call_id"] != tool_call_id]
            self.record["tool_calls"] = [*calls, entry]
            await self._save()

    def call_ids(self) -> set[str]:
        """The ID of every tool call this run has made or asked for, and of
        those that earlier runs of its work left it."""
        ids = {
            call["tool_call_id"]
            for call in [*(self.record.get("tool_calls") or []), *(self.record.get("carried") or [])]
        }
        ids.update(a["tool_call_id"] for a in self.record.get("approvals") or [] if a.get("tool_call_id"))
        for message in (self.record.get("context") or {}).get("messages") or []:
            ids.update(
                call["id"]
                for call in (message.get("metadata") or {}).get("tool_calls") or []
                if isinstance(call, dict) and call.get("id")
            )
        return ids

    def tool_never_began(
        self, *, tool_call_id: str, tool_name: str, provider: str | None,
        parent_tool_call_id: str | None = None, idempotent: bool = False,
    ) -> None:
        """A call that failed before it was recorded as started. It changed nothing,
        and the next save has it. Left out, a progress note that failed so was
        missing, the next note read as telling of all that came before, and an
        action was done twice (a long run with faults, 2026-12-30).

        A call that has an entry keeps it: it says what the call did before it
        waited for a person, or before the process stopped."""
        if any(c["tool_call_id"] == tool_call_id for c in self.record["tool_calls"]):
            return
        now = _now()
        self.record["tool_calls"] = [
            *self.record["tool_calls"],
            {
                "tool_call_id": tool_call_id, "parent_tool_call_id": parent_tool_call_id,
                "tool_name": tool_name, "provider": provider, "idempotent": bool(idempotent),
                "step": self.record["step"], "state": "not_run", "outcome": "error",
                "started_at": now, "ended_at": now,
            },
        ]

    async def tool_finished(
        self,
        *,
        tool_call_id: str,
        outcome: str,
        state: str = "completed",
        may_have_acted: bool = False,
    ) -> None:
        """Record how a call ended. ``may_have_acted`` marks a failed call
        whose tool had begun: an error can come after the effect."""
        async with self._lock:
            for call in self.record["tool_calls"]:
                if call["tool_call_id"] == tool_call_id:
                    call.update(state=state, outcome=outcome, ended_at=_now())
                    if may_have_acted:
                        call["may_have_acted"] = True
            await self._save()

    async def note_repeat_answer(
        self, lost_call_ids: list[str], *, decision: str, by: str, digest: str | None,
        alone: bool = False,
    ) -> None:
        """These calls were lost, and ``by`` might have repeated them: whether it
        was let run, and the digest of the arguments that the answer is about.
        ``alone``: nobody was asked."""
        async with self._lock:
            for call in [*self.record["tool_calls"], *(self.record.get("carried") or [])]:
                if call["tool_call_id"] in lost_call_ids:
                    call[ANSWERS] = [
                        *answers_on(call),
                        {"decision": decision, "by": by, "digest": digest, **({"alone": True} if alone else {})},
                    ]
            await self._save()

    async def wait_with(self, approval_id: str, tool_call_id: str) -> None:
        """Have a call wait for an approval another call asked for."""
        for approval in self.record.get("approvals") or []:
            waiting = list(approval.get("also_waiting") or [])
            if approval["approval_id"] == approval_id and tool_call_id not in waiting:
                await self.update_approval(approval_id, also_waiting=[*waiting, tool_call_id])

    async def finish(
        self,
        status: str,
        *,
        usage: Any = None,
        error: BaseException | dict[str, Any] | None = None,
        budgets: dict[str, Any] | None = None,
        termination_reason: str | None = None,
        let_go: bool = False,
    ) -> None:
        """Record how this segment of the run ended.

        ``let_go``: the run has not ended, its process has (``was_let_go``).
        The record stays ``running``, with no heartbeat, which is a run that
        the sweep for orphaned runs may take at once.
        """
        async with self._lock:
            self.let_go = let_go
            self.record["status"] = "running" if let_go else status
            if termination_reason is not None:
                self.record["termination_reason"] = termination_reason
            elif self.record.get("termination_reason") == WORKER_GONE:
                self.record.pop("termination_reason")  # from the segment before
            if usage is not None:
                # A resumed run adds this segment's usage to the earlier ones.
                self.record["usage"] = _add_usage(self.record.get("usage") or {}, _usage_dict(usage))
            if error is not None:
                # Credentials the runtime holds never reach a record that
                # GET /runs/{id} serves. A caller that holds more redaction
                # (the privacy filter) passes the error already as a dict.
                described = (
                    dict(error)
                    if isinstance(error, dict)
                    else {"type": type(error).__name__, "message": str(error)}
                )
                self.record["error"] = scrub_credentials(described)
            if status in SIDE_EFFECT_STATUSES:
                note_side_effects(self.record)
            if budgets:
                # What the run spent, per scope, kept once its own counter is gone.
                self.record["budgets"] = budgets
            await self._save()
            # Counted once the record says it, so /prometheus never reads
            # ahead of GET /runs/{id}. A segment that pauses counts too: the
            # pauses are how many runs waited for a person.
            # Practice is no run of the app's. Its model calls count: they are paid for.
            if current_practice() is None:
                COUNTERS.inc(
                    "omniserve_runs_finished_total",
                    status=status,
                    reason=termination_reason or "none",
                )

    async def note_continuation(self, tool_call_id: str) -> None:
        """This call was paused with its worker, and runs again on resume to
        continue it: that run is not a new call, so it is not charged again.
        Charged, it spent the grant its worker was waiting for, and a
        tool_calls budget granted its shortfall never converged (the rc8
        gate, C)."""
        async with self._lock:
            pending = self.record.setdefault("continuations", [])
            if tool_call_id not in pending:
                pending.append(tool_call_id)
            await self._save()

    async def take_continuation(self, tool_call_id: str) -> bool:
        """Whether this dispatch continues a paused call (once)."""
        async with self._lock:
            pending = self.record.get("continuations") or []
            if tool_call_id not in pending:
                return False
            pending.remove(tool_call_id)
            await self._save()
            return True

    async def note_delegation(self, *, tool_call_id: str, name: str, child_run_id: str) -> None:
        """Which child run a delegation of this call started: a finished
        worker is not run again when the call runs again after a pause."""
        async with self._lock:
            noted = [
                d for d in self.record.get("delegations", [])
                if not (d["tool_call_id"] == tool_call_id and d["name"] == name)
            ]
            self.record["delegations"] = [*noted, {"tool_call_id": tool_call_id, "name": name, "child_run_id": child_run_id}]
            await self._save()

    async def add_approval(self, approval: dict[str, Any]) -> None:
        async with self._lock:
            self.record.setdefault("approvals", []).append(dict(approval))
            await self._save()

    async def update_approval(self, approval_id: str, **fields: Any) -> None:
        async with self._lock:
            for approval in self.record.setdefault("approvals", []):
                if approval["approval_id"] == approval_id:
                    approval.update(fields)
            await self._save()

    async def keep_approvals_for(self, tool_call_id: str) -> None:
        """Give back the approvals this call used, because it did not run.

        A call that asked, was approved and resumed is authorized before it is
        charged. When the budget then refused it, the person's yes had already
        been marked used, so the grant and the next resume asked for the same
        approval again (0.5.1, found checking A3). The decision stands until
        the call runs.
        """
        async with self._lock:
            changed = False
            for approval in self.record.get("approvals", []):
                if (
                    approval.get("tool_call_id") == tool_call_id
                    and approval.get("status") == "used"
                    and approval.get("decision") == "approve"
                    and approval.get("used_at")
                ):
                    approval.update(status="approved", used_at=None, used_for_approval_id=None)
                    changed = True
            if changed:
                await self._save()

    async def add_budget_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Ask a person for more budget. A second refusal of the same budget
        and meter while one waits adds to it: two refused calls of one turn
        made two requests, and one grant did not cover them (the 0.5.0rc5
        gate). Returns the request the run waits on."""
        async with self._lock:
            requests = self.record.setdefault("budget_requests", [])
            waiting = next(
                (
                    r
                    for r in requests
                    if r.get("status") == "pending"
                    and r.get("key") == request.get("key")
                    and r.get("meter") == request.get("meter")
                ),
                None,
            )
            # Each refused call counts once, keyed by the call ("for"): a
            # recovery refuses the same not-run calls again, and adding them
            # doubled the shortfall (the 0.5.0rc6 gate).
            key = request.get("for") or "model"
            share = {"needed": request.get("needed") or 0, "shortfall": request.get("shortfall") or 0}
            # Every worker waiting on this budget, so each is resumed, not
            # only the first: two workers stopped by one budget merged into
            # one request and the second restarted from scratch (the rc8
            # gate, B7-2).
            delegated = (
                {
                    "name": request["delegated_name"],
                    "run_id": request["delegated_run_id"],
                    "request_id": request.get("delegated_request_id"),
                }
                if request.get("delegated_run_id")
                else None
            )
            if waiting is None:
                waiting = dict(request)
                waiting["refusals"] = {key: share}
                waiting["delegated"] = [delegated] if delegated else []
                requests.append(waiting)
            else:
                if delegated and delegated["run_id"] not in {
                    d["run_id"] for d in waiting.setdefault("delegated", [])
                }:
                    waiting["delegated"].append(delegated)
                refusals = waiting.setdefault(
                    "refusals",
                    {"earlier": {"needed": waiting.get("needed") or 0,
                                 "shortfall": waiting.get("shortfall") or 0}},
                )
                refusals[key] = share
                for field in ("needed", "shortfall"):
                    waiting[field] = sum(r[field] for r in refusals.values())
            await self._save()
            return dict(waiting)

    async def add_unrecorded_charges(self, charges: list[dict[str, Any]]) -> None:
        """Keep charges the budget store could not take after the work was done.

        They are on the record so a person can see what the counters do not
        show: ``/runs/{id}/budget`` lists them per budget.
        """
        async with self._lock:
            self.record.setdefault("unrecorded_charges", []).extend(charges)
            await self._save()

    async def reload(self) -> None:
        """Take the stored record as current (after someone else changed it)."""
        async with self._lock:
            stored = await self.load()
            if stored is not None:
                self._version = stored.pop("version")
                self.record = stored

    async def load(self) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        return await self.store.get_run_state(self.run_id)

    @asynccontextmanager
    async def active(self):
        """Make this the current run for code running inside it."""
        token = _CURRENT.set(self)
        try:
            yield self
        finally:
            _CURRENT.reset(token)


async def update_from_outside(store: Any, run_id: str, change) -> dict[str, Any]:
    """Change a run's record from outside the process running it (steering,
    interrupt). ``change(record)`` edits the record; a concurrent save by the
    run is retried against the fresh record."""
    for _ in range(10):
        record = await store.get_run_state(run_id)
        if record is None:
            raise LookupError(f"No run {run_id}")
        version = record.pop("version")
        result = change(record)
        try:
            await store.save_run_state(record, expected_version=version)
            return result
        except RunStateConflict:
            await asyncio.sleep(0.01)
    raise RunStateConflict(f"Run {run_id} keeps changing; try again")


def lease_expired(record: dict[str, Any], now: datetime | None = None) -> bool:
    """Whether a running record's owner has stopped refreshing its heartbeat."""
    heartbeat = record.get("heartbeat_at")
    if not heartbeat:
        return True
    lease = record.get("lease_seconds") or 60
    age = ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(heartbeat)).total_seconds()
    return age > lease


def was_let_go(record: dict[str, Any]) -> bool:
    """Whether the process working on this run stopped in good order, as in a
    deploy, and left it for the next one. A run whose process died still has the
    heartbeat of that process."""
    return (
        record.get("status") == "running"
        and not record.get("heartbeat_at")
        and record.get("termination_reason") == WORKER_GONE
    )


def resume_cause(record: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Why a run is being resumed, read from the record it resumes from.

    The cause is the state the run was left in: a decided approval
    (``approval``), a budget decision (``budget_grant`` or ``budget_denied``),
    a stop that was asked for (``interrupted``), a process that stopped in good
    order (``worker_gone``), or a process that stopped
    refreshing its lease (``recovered_after_lapsed_lease``, with the owner it
    had and how long the run sat orphaned). Added after the support desk
    chaos run (2026-10-07), where a resumed run's trace did not say which.
    """
    status = record.get("status")
    if was_let_go(record):
        return {"cause": WORKER_GONE, "previous_owner": record.get("owner")}
    if status == "awaiting_approval":
        return {"cause": "approval"}
    if status == "awaiting_budget":
        requests = record.get("budget_requests") or []
        granted = any(request.get("status") == "granted" for request in requests)
        return {"cause": "budget_grant" if granted else "budget_denied"}
    if status == "interrupted":
        return {"cause": "interrupted"}
    heartbeat = record.get("heartbeat_at")
    if status == "running" and heartbeat:
        lease = record.get("lease_seconds") or 60
        expired = datetime.fromisoformat(heartbeat) + timedelta(seconds=lease)
        orphaned = ((now or datetime.now(timezone.utc)) - expired).total_seconds()
        return {
            "cause": "recovered_after_lapsed_lease",
            "previous_owner": record.get("owner"),
            "lease_expired_at": expired.isoformat(),
            "orphaned_seconds": max(0, round(orphaned, 3)),
        }
    return {"cause": "explicit"}


def decided_waiting(
    record: dict[str, Any],
    *,
    grace_seconds: float,
    now: datetime | None = None,
    include_expired: bool = False,
) -> dict[str, Any] | None:
    """What a waiting run was decided as, when nobody has resumed it since.

    A run waiting for approval or a budget is only picked up by the sweep when
    every decision it waits on is made (``not_resumable`` is None) and the last
    of them is older than the grace period, which leaves a client that is about
    to resume the time to do it. Returns ``{"decision": ..., "decided_at": ...}``
    (``approved``, ``denied``, ``granted``, ``expired`` or ``mixed``), or None.

    An approval nobody decided in time stays ``pending`` on the record until a
    resume or a late decision marks it. With ``include_expired`` it counts as
    decided when it expired; without it, a run whose approvals all ran out is
    not picked up.

    Found by the support desk ramp at 100 users (2026-10-07): 119 runs sat in
    ``awaiting_approval`` with their approval ``approved``, because the resume
    that would continue them had been answered 503 and not retried.
    """
    status = record.get("status")
    if status == "awaiting_approval":
        decisions = record.get("approvals") or []
    elif status == "awaiting_budget":
        decisions = record.get("budget_requests") or []
    else:
        return None
    if not decisions or not_resumable(record, record["run_id"]) is not None:
        return None
    # A decision recorded before decided_at existed counts from the run's last
    # save. One still pending here is past its expiry: ``not_resumable`` is None.
    counted = [
        (item["expires_at"], "expired")
        if item.get("status") == "pending"
        else (
            item.get("decided_at") or record.get("updated_at") or record["created_at"],
            item.get("status"),
        )
        for item in decisions
        if include_expired or item.get("status") != "pending"
    ]
    stamps = [datetime.fromisoformat(at) for at, _ in counted]
    if not stamps:
        return None
    decided_at = max(stamps)
    if ((now or datetime.now(timezone.utc)) - decided_at).total_seconds() < grace_seconds:
        return None
    # An approval the run already used, at an earlier pause, is not the answer
    # it is waiting for now.
    outcomes = {status for _, status in counted}
    outcomes = outcomes - {"used"} or outcomes
    return {
        "decision": outcomes.pop() if len(outcomes) == 1 else "mixed",
        "decided_at": decided_at.isoformat(),
    }


# The statuses that end a run before its answer, where a client has to know
# what the run already did: it may start a new run instead of resuming.
SIDE_EFFECT_STATUSES = frozenset({"timeout", "failed"})


def _effect_of(call: dict[str, Any]) -> str | None:
    """``success``, ``unknown``, or None for a call that changed nothing."""
    outcome = call.get("outcome")
    if outcome == "success":
        return "success"
    if (
        outcome in {"unknown", "cancelled", "timeout"}
        or call.get("state") == "started"
        or call.get("may_have_acted")
    ):
        return "unknown"
    return None


def cut_off_with_its_program(call: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> bool:
    """A call a ``run_code`` program was making when the program was stopped:
    nothing was left to record how it ended, and it still reads "started"."""
    parent = by_id.get(call.get("parent_tool_call_id") or "")
    return call.get("state") == "started" and parent is not None and parent.get("state") != "started"


# Where a lost call keeps what was decided about calls that may repeat it.
ANSWERS = "repeat_answers"
# What an answer says it came from, when a tool's own check gave it.
BY_CHECK = "check"


def answers_on(call: dict[str, Any]) -> list[dict[str, Any]]:
    """The answers a lost call holds. Records of 0.8.2 hold one, by itself."""
    before = call.get("repeat_answer")
    return [*([before] if before else []), *(call.get(ANSWERS) or [])]


def exact_arguments(record: dict[str, Any], call: dict[str, Any]) -> dict[str, Any] | None:
    """The arguments a recorded call was made with, or None when the record no
    longer has them as they were (the privacy filter changed them)."""
    for approval in record.get("approvals") or []:
        changed = approval.get("edited_arguments")  # by the person who approved it
        if changed and approval.get("tool_call_id") == call["tool_call_id"]:
            return changed if arguments_digest(changed) == call.get("arguments_digest") else None
    for message in reversed((record.get("context") or {}).get("messages") or []):
        for made in (message.get("metadata") or {}).get("tool_calls") or []:
            if made.get("id") != call["tool_call_id"]:
                continue
            raw = (made.get("function") or {}).get("arguments")
            try:
                arguments = json.loads(raw or "{}") if isinstance(raw, str) else raw
            except ValueError:
                return None
            same = arguments_digest(arguments) == call.get("arguments_digest")
            return arguments if same and isinstance(arguments, dict) else None
    return None


def arguments_of(record: dict[str, Any], call: dict[str, Any]) -> dict[str, Any] | None:
    """What a call of this run, or one that was handed to it, was made with."""
    return call.get("arguments") if call.get("from_run") else exact_arguments(record, call)


def shown_arguments(record: dict[str, Any], call: dict[str, Any]) -> str:
    """A lost call's arguments, to put in a sentence for a person."""
    arguments = arguments_of(record, call)
    if arguments is None:
        return ""
    text = json.dumps(arguments, default=str, ensure_ascii=False)
    return ", " + (text if len(text) <= 200 else text[:197] + "...")


def settled(call: dict[str, Any], answers: list[dict[str, Any]] | None = None) -> bool:
    """Whether an answer says what is to become of this lost call itself: a
    check's, or one about its own arguments."""
    digest = call.get("arguments_digest")
    return any(
        answer["decision"] != "pending"
        and (answer["by"] == BY_CHECK or digest is None or answer["digest"] == digest)
        for answer in (answers_on(call) if answers is None else answers)
    )


def nearest_first(
    record: dict[str, Any], lost: list[dict[str, Any]], now: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Lost calls, the likest to the one being made first, then the latest. A
    person who was asked to pay Ada was told of Cy's lost payment, the latest
    one, and paid Ada twice (the second review, 2026-12-29)."""
    now = now or {}
    asked = arguments_of(record, now) if now else None

    def how_near(item: tuple[int, dict[str, Any]]) -> tuple[bool, float, int]:
        place, call = item
        same = now.get("arguments_digest") is not None and (
            call.get("arguments_digest") == now.get("arguments_digest")
        )
        near = likeness(arguments_of(record, call), asked).values()
        # The number of arguments that are the same says more than how alike
        # the rest of the text is.
        return same, sum(1 for value in near if value == 1.0) + sum(near) / 100, place

    return [call for _, call in sorted(enumerate(lost), key=how_near, reverse=True)]


def others_too(record: dict[str, Any], lost: list[dict[str, Any]]) -> str:
    """The lost calls that a question doesn't name first, for the person asked."""
    if not lost:
        return ""
    shown = [shown_arguments(record, call).removeprefix(", ") for call in lost[:3]]
    shown = [text for text in shown if text]
    more = len(lost) - len(shown)
    named = "; ".join([*shown, *([f"{more} more"] if more else [])])
    return f" {'This one was' if len(lost) == 1 else 'These were'} cut off too: {named}."


def refused(call: dict[str, Any]) -> bool:
    """Whether somebody said no to doing a lost call again. What came of the
    first one is as unknown as before."""
    return any(
        answer["decision"] == "deny"
        and answer["by"] != BY_CHECK
        and answer["digest"] == call.get("arguments_digest")
        for answer in answers_on(call)
    )


def is_known_done(answers: list[dict[str, Any]]) -> bool:
    """Whether somebody, or a check, said that a lost call did take effect."""
    return any(a.get("happened") or (a["by"] == BY_CHECK and a["decision"] == "deny") for a in answers)


def was_repeated_or_checked(call: dict[str, Any]) -> bool:
    """Whether nothing is left to doubt about a lost call: a check knows, or it
    was done again with somebody's yes."""
    return settled(call) and not refused(call)


def earlier_calls(
    record: dict[str, Any],
    *,
    tool_name: str | None,
    tool_call_id: str | None,
    arguments_digest: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """The calls of this run that a person approving this one must know about,
    and the sentence that says so.

    A call to the same tool whose outcome is unknown always counts: approving
    the repeat may do the work twice, and the repeat rarely looks different
    from the first (a second approval after a crash was answered yes, and paid
    twice, in 30 of 30 runs: 2026-12-27). One that finished counts only when
    its arguments were the same. A call still running is not named: two calls
    of one turn are two questions.
    """
    found = []
    calls = record.get("tool_calls") or []
    by_id = {call.get("tool_call_id"): call for call in calls}
    for call in calls:
        if (
            call.get("idempotent")
            or call.get("tool_name") != tool_name
            or call.get("tool_call_id") == tool_call_id
            or (call.get("state") == "started" and not cut_off_with_its_program(call, by_id))
        ):
            continue
        same = arguments_digest is not None and call.get("arguments_digest") == arguments_digest
        kind = _effect_of(call)
        if kind == "unknown" or (kind == "success" and same):
            found.append(
                {
                    "tool_call_id": call.get("tool_call_id"),
                    "outcome": kind,
                    "same_arguments": same,
                    "started_at": call.get("started_at"),
                }
            )
    # The ones an earlier run of the same task or goal left behind.
    for call in record.get("carried") or []:
        if call.get("tool_name") == tool_name and not was_repeated_or_checked(call):
            found.append(
                {
                    "tool_call_id": call.get("tool_call_id"),
                    "outcome": "unknown",
                    "same_arguments": arguments_digest is not None
                    and call.get("arguments_digest") == arguments_digest,
                    "started_at": call.get("started_at"),
                    "from_run": call.get("from_run"),
                }
            )
    unknown = [call for call in found if call["outcome"] == "unknown"]
    if unknown:
        ids = {call["tool_call_id"] for call in unknown}
        held = [
            call for call in [*calls, *(record.get("carried") or [])]
            if call.get("tool_call_id") in ids
        ]
        nearest, *rest = nearest_first(record, held, by_id.get(tool_call_id))
        which = "the same arguments"
        if arguments_digest is None or nearest.get("arguments_digest") != arguments_digest:
            which = f"different arguments{shown_arguments(record, nearest)}"
        where = "an earlier run" if nearest.get("from_run") else "this run"
        return found, (
            f"An earlier {tool_name} call in {where}, with {which}, may already "
            "have taken effect: its outcome is unknown. Check before you approve this one."
            + ("" if not refused(nearest) else " Somebody already said no to doing it again.")
            + others_too(record, rest)
        )
    if found:
        return found, (
            f"An earlier {tool_name} call in this run, with the same arguments, already "
            "completed. Approving this one runs it again."
        )
    return found, None


def side_effects(record: dict[str, Any]) -> list[dict[str, str]]:
    """The calls of a run that may have changed something outside it.

    Only calls whose tool is not idempotent count: a read changes nothing. A
    call that completed is ``success``; one that started and did not finish
    (cancelled by a deadline, timed out, or cut off) is ``unknown``, the word
    the durable-run rules use. So is one whose tool raised after it began: a
    refund can go out before the error. A call that returned an error of its
    own, was refused or never began is left out. Arguments are not repeated: a
    call is named by its tool and id. Found by the support desk chaos run (2026-10-07): a refund, then a
    timeout, and a response that said nothing about the refund.
    """
    found = []
    for call in record.get("tool_calls") or []:
        if call.get("idempotent"):
            continue
        kind = _effect_of(call)
        if kind is None:
            continue
        found.append(
            {
                "tool_name": call.get("tool_name"),
                "tool_call_id": call.get("tool_call_id"),
                "outcome": kind,
            }
        )
    return found


def note_side_effects(record: dict[str, Any]) -> None:
    """Put the run's side effects on its record and on its error."""
    found = side_effects(record)
    if found:
        record["side_effects"] = found
        if isinstance(record.get("error"), dict):
            record["error"] = {**record["error"], "side_effects": found}
    else:
        record.pop("side_effects", None)


def not_resumable(record: dict[str, Any], run_id: str) -> str | None:
    """Why a run cannot be continued now, or None if it can.

    A run continues from its record when it is waiting on nothing (an
    approval or budget decision already made), was interrupted, or is
    "running" in a process that stopped refreshing its heartbeat.
    """
    status = record["status"]
    if status == "awaiting_approval":
        # One past its expiry holds nothing: the resume refuses its call as
        # expired.
        now = datetime.now(timezone.utc)
        pending = [
            a["approval_id"]
            for a in record.get("approvals", [])
            if a["status"] == "pending"
            and not (a.get("expires_at") and datetime.fromisoformat(a["expires_at"]) < now)
        ]
        if pending:
            return f"Run {run_id} is still waiting for approval: {', '.join(pending)}"
        return None
    if status == "awaiting_budget":
        pending = [
            request["request_id"]
            for request in record.get("budget_requests", [])
            if request["status"] == "pending"
        ]
        if pending:
            return (
                f"Run {run_id} is still waiting for a budget decision: "
                f"{', '.join(pending)}"
            )
        return None
    if status == "interrupted":
        return None
    if status == "running":
        if lease_expired(record):
            return None
        return f"Run {run_id} is running in another process (its heartbeat is current)"
    return f"Run {run_id} is {status}; only a waiting or stopped run can resume"


def _usage_dict(usage: Any) -> dict[str, Any]:
    if isinstance(usage, dict):
        return dict(usage)
    fields = ("requests", "request_tokens", "response_tokens", "total_tokens")
    return {name: getattr(usage, name, None) for name in fields if hasattr(usage, name)}


def _add_usage(before: dict[str, Any], segment: dict[str, Any]) -> dict[str, Any]:
    total = dict(before)
    for key, value in segment.items():
        if isinstance(value, (int, float)) and isinstance(total.get(key), (int, float)):
            total[key] = total[key] + value
        elif value is not None:
            total[key] = value
    return total


def waiting_for_approval(tool_call_id: str) -> bool:
    """Whether governance recorded a pending approval for this call, or for a
    call a program made inside it (`run_code`)."""
    run = current_run()
    return run is not None and any(
        approval["status"] == "pending"
        and (
            approval.get("tool_call_id") == tool_call_id
            or str(approval.get("tool_call_id") or "").startswith(f"{tool_call_id}.")
            or tool_call_id in (approval.get("also_waiting") or [])
        )
        for approval in run.record.get("approvals", [])
    )

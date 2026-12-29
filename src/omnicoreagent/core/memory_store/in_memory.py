from typing import Any, Callable
import threading
import uuid
import asyncio
from omnicoreagent.core.memory_store.base import AbstractMemoryStore
from omnicoreagent.core.budgets import (
    apply_to_counters,
    budget_checks,
    counters_view,
    legacy_budget_parts,
    refusal_for,
)
from omnicoreagent.core.logging import logger
from omnicoreagent.core.memory_store.utils import utc_now_str
from omnicoreagent.core.summarizer.summarizer_engine import (
    apply_summarization_logic,
)
from omnicoreagent.core.summarizer.summarizer_types import SummaryConfig
import copy


class InMemoryStore(AbstractMemoryStore):
    """In memory store - Database compatible version with lifecycle tracking."""

    def __init__(
        self,
    ) -> None:
        """Initialize memory storage."""
        self.sessions_history: dict[str, list[dict[str, Any]]] = {}
        self.memory_config: dict[str, Any] = {}
        self.summary_config: SummaryConfig = SummaryConfig()
        self.summarize_fn: Callable | None = None
        self._lock = threading.RLock()
        self.run_states: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        # 0.5.x counters (one document per key), moved into ``budgets`` on
        # first touch; and the current shape: counters, holds and grants per key.
        self.budget_states: dict[str, dict[str, Any]] = {}
        self.budgets: dict[str, dict[str, Any]] = {}

    def set_memory_config(
        self,
        mode: str,
        value: int = None,
        summary_config: dict = None,
        summarize_fn: Callable = None,
    ) -> None:
        """Set global memory strategy.

        Args:
            mode: Memory mode ('sliding_window', 'token_budget')
            value: Optional value (e.g., window size or token limit)
            summary_config: Optional summarization configuration
            summarize_fn: Optional async function to generate summaries
        """
        valid_modes = {"sliding_window", "token_budget"}
        if mode.lower() not in valid_modes:
            raise ValueError(
                f"Invalid memory mode: {mode}. Must be one of {valid_modes}."
            )

        self.memory_config = {
            "mode": mode,
            "value": value,
        }

        if summary_config:
            self.summary_config = SummaryConfig(**summary_config)

        if summarize_fn:
            self.summarize_fn = summarize_fn

    async def store_message(
        self,
        role: str,
        content: str,
        metadata: dict,
        session_id: str,
    ) -> None:
        """Store a message in memory."""
        metadata_copy = dict(metadata)

        if "agent_name" in metadata_copy and isinstance(
            metadata_copy["agent_name"], str
        ):
            metadata_copy["agent_name"] = metadata_copy["agent_name"].strip()

        message = {
            "id": str(uuid.uuid4()),
            "role": role,
            "content": content,
            "session_id": session_id,
            "timestamp": utc_now_str(),
            "msg_metadata": metadata_copy,
            "status": "active",
            "inactive_reason": None,
            "summary_id": None,
        }
        with self._lock:
            if session_id not in self.sessions_history:
                self.sessions_history[session_id] = []
            self.sessions_history[session_id].append(message)

    async def get_messages(
        self, session_id: str = None, agent_name: str = None
    ) -> list[dict[str, Any]]:
        session_id = session_id or "default_session"

        with self._lock:
            if session_id not in self.sessions_history:
                self.sessions_history[session_id] = []
            messages = [
                msg
                for msg in self.sessions_history[session_id]
                if msg.get("status", "active") == "active"
            ]

        if agent_name:
            agent_name_norm = agent_name.strip()
            messages = [
                msg
                for msg in messages
                if (msg.get("msg_metadata", {}).get("agent_name") or "").strip()
                == agent_name_norm
            ]

        messages, summary_msg, summarized_ids = await apply_summarization_logic(
            messages=messages,
            memory_config=self.memory_config,
            summary_config=self.summary_config,
            summarize_fn=self.summarize_fn,
            agent_name=agent_name,
        )

        if summarized_ids and summary_msg:
            summary_id = str(uuid.uuid4())
            summary_msg["id"] = summary_id
            summary_msg["session_id"] = session_id
            summary_msg["status"] = "active"
            summary_msg["timestamp"] = utc_now_str()

            async def _background_persist_summary():
                with self._lock:
                    self.sessions_history[session_id].insert(0, summary_msg)

                await self.mark_messages_summarized(
                    message_ids=summarized_ids,
                    summary_id=summary_id,
                    retention_policy=getattr(
                        self.summary_config.retention_policy,
                        "value",
                        self.summary_config.retention_policy,
                    ),
                )

            asyncio.create_task(_background_persist_summary())

        return [copy.deepcopy(m) for m in messages]

    async def clear_memory(
        self, session_id: str = None, agent_name: str = None
    ) -> None:
        """Clear memory for a session or all memory.

        Args:
            session_id: Session ID to clear (if None, clear all)
            agent_name: Optional agent name to filter by
        """
        try:
            if session_id and session_id in self.sessions_history:
                if agent_name:
                    self.sessions_history[session_id] = [
                        msg
                        for msg in self.sessions_history[session_id]
                        if msg.get("msg_metadata", {}).get("agent_name") != agent_name
                    ]
                else:
                    del self.sessions_history[session_id]
            elif agent_name:
                for sess_id in list(self.sessions_history.keys()):
                    self.sessions_history[sess_id] = [
                        msg
                        for msg in self.sessions_history[sess_id]
                        if msg.get("msg_metadata", {}).get("agent_name") != agent_name
                    ]
                    if not self.sessions_history[sess_id]:
                        del self.sessions_history[sess_id]
            else:
                self.sessions_history = {}

        except Exception as e:
            logger.error(f"Failed to clear memory: {e}")

    async def mark_messages_summarized(
        self,
        message_ids: list[str],
        summary_id: str,
        retention_policy: str = "keep",
    ) -> None:
        """Mark messages as summarized (inactive or delete based on policy).

        Args:
            message_ids: List of message IDs to mark as summarized
            summary_id: ID of the summary message that replaces these
            retention_policy: 'keep' to mark inactive, 'delete' to remove
        """
        if not message_ids:
            return

        message_ids_set = set(message_ids)

        with self._lock:
            for session_id in self.sessions_history:
                if retention_policy == "delete":
                    self.sessions_history[session_id] = [
                        msg
                        for msg in self.sessions_history[session_id]
                        if msg.get("id") not in message_ids_set
                    ]
                else:
                    for msg in self.sessions_history[session_id]:
                        if msg.get("id") in message_ids_set:
                            msg["status"] = "inactive"
                            msg["inactive_reason"] = "summarized"
                            msg["summary_id"] = summary_id

        logger.debug(
            f"{'Deleted' if retention_policy == 'delete' else 'Marked inactive'} "
            f"{len(message_ids)} summarized messages"
        )

    async def save_run_state(self, record: dict, expected_version: int | None) -> int:
        from omnicoreagent.core.runs import RunStateConflict

        with self._lock:
            run_id = record["run_id"]
            current = self.run_states.get(run_id)
            if expected_version is None:
                if current is not None:
                    raise RunStateConflict(f"Run {run_id} already exists")
            elif current is None or current["version"] != expected_version:
                raise RunStateConflict(f"Run {run_id} changed since version {expected_version}")
            version = (expected_version or 0) + 1
            self.run_states[run_id] = {**copy.deepcopy(record), "version": version}
            return version

    async def get_run_state(self, run_id: str) -> dict | None:
        with self._lock:
            record = self.run_states.get(run_id)
            return copy.deepcopy(record) if record is not None else None

    async def list_run_states(
        self, session_id: str | None = None, status: str | None = None, limit: int = 100
    ) -> list[dict]:
        with self._lock:
            records = [
                copy.deepcopy(r)
                for r in self.run_states.values()
                if (session_id is None or r.get("session_id") == session_id)
                and (status is None or r.get("status") == status)
            ]
        return sorted(records, key=lambda r: r.get("created_at") or "")[:limit]

    async def claim_session(self, session_id: str, user_id: str) -> str:
        with self._lock:
            now = utc_now_str()
            session = self.sessions.setdefault(
                session_id,
                {"session_id": session_id, "user_id": user_id, "created_at": now, "last_active_at": now},
            )
            if session["user_id"] == user_id:
                session["last_active_at"] = now
            return session["user_id"]

    async def get_session(self, session_id: str) -> dict | None:
        with self._lock:
            session = self.sessions.get(session_id)
            return dict(session) if session is not None else None

    async def list_sessions(self, user_id: str, limit: int = 100) -> list[dict]:
        with self._lock:
            mine = [dict(item) for item in self.sessions.values() if item["user_id"] == user_id]
        return sorted(mine, key=lambda item: item["last_active_at"], reverse=True)[:limit]

    async def delete_session(self, session_id: str) -> None:
        with self._lock:
            self.sessions_history.pop(session_id, None)
            self.run_states = {
                run_id: record for run_id, record in self.run_states.items()
                if record.get("session_id") != session_id
            }
            self.sessions.pop(session_id, None)

    async def delete_finished_run_states(self, *, before: str, statuses: tuple[str, ...]) -> int:
        with self._lock:
            expired = [
                run_id
                for run_id, record in self.run_states.items()
                if record.get("status") in statuses and (record.get("created_at") or "") < before
            ]
            for run_id in expired:
                del self.run_states[run_id]
        return len(expired)

    async def delete_budget_state(self, key: str) -> None:
        with self._lock:
            self.budget_states.pop(key, None)
            self.budgets.pop(key, None)

    def _budget(self, key: str) -> dict[str, Any]:
        """One key's counters, holds and grants; the lock is held. A counter
        left in the 0.5.x shape is moved in the first time it is touched."""
        entry = self.budgets.get(key)
        if entry is None:
            entry = self.budgets[key] = {"counters": {}, "holds": {}, "history": []}
        legacy = self.budget_states.pop(key, None)
        if legacy is not None:
            parts = legacy_budget_parts(legacy)
            for meter, values in parts["counters"].items():
                row = entry["counters"].setdefault(
                    meter, {"spent": 0.0, "reserved": 0.0, "granted": 0.0}
                )
                for name, amount in values.items():
                    row[name] += amount
            entry["holds"].update(parts["holds"])
            entry["history"].extend(parts["history"])
        return entry

    async def get_budget_state(self, key: str) -> dict | None:
        with self._lock:
            return counters_view(key, copy.deepcopy(self._budget(key)["counters"]))

    async def apply_budget_change(self, key: str, change: dict) -> dict:
        # No await inside: one change is atomic against every other task, and
        # the lock makes it so against other threads too.
        with self._lock:
            entry = self._budget(key)
            return apply_to_counters(
                entry["counters"], entry["holds"], entry["history"], change
            )

    batches_budget_changes = True

    async def apply_budget_changes(self, changes: list[tuple[str, dict]]) -> list[dict]:
        """Several keys' changes of one call: all of them or none (see the SQL
        store). Every check is made before any change, in the caller's order,
        under the one lock."""
        with self._lock:
            entries = [self._budget(key) for key, _ in changes]
            for index, ((_, change), entry) in enumerate(zip(changes, entries)):
                refused = refusal_for(budget_checks(change), entry["counters"])
                if refused:
                    return [
                        {"refused": refused if i == index else None, "totals": {}, "released": 0}
                        for i in range(len(changes))
                    ]
            return [
                apply_to_counters(entry["counters"], entry["holds"], entry["history"], change)
                for (_, change), entry in zip(changes, entries)
            ]

    async def get_budget_states(self, keys: list[str]) -> dict[str, dict | None]:
        with self._lock:
            return {
                key: counters_view(key, copy.deepcopy(self._budget(key)["counters"])) for key in keys
            }

    async def get_budget_grant_history(self, key: str) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._budget(key)["history"])

    async def list_budget_holds(self, key: str) -> list[dict]:
        with self._lock:
            return [
                {"id": hold_id, **copy.deepcopy(held)}
                for hold_id, held in self._budget(key)["holds"].items()
            ]

    async def save_budget_state(self, state: dict, expected_version: int | None) -> int:
        from omnicoreagent.core.runs import RunStateConflict

        with self._lock:
            key = state["key"]
            current = self.budget_states.get(key)
            if expected_version is None:
                if current is not None:
                    raise RunStateConflict(f"Budget {key} already exists")
            elif current is None or current["version"] != expected_version:
                raise RunStateConflict(f"Budget {key} changed since version {expected_version}")
            version = (expected_version or 0) + 1
            self.budget_states[key] = {**copy.deepcopy(state), "version": version}
            return version

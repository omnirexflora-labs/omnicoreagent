import inspect
from typing import Any, Optional, Callable
import os

from omnicoreagent.core.memory_store.in_memory import InMemoryStore
from omnicoreagent._optional import load_optional
from omnicoreagent.core.logging import logger
from omnicoreagent.core.memory_store.utils import normalize_metadata
from omnicoreagent.core.memory_store.base import AbstractMemoryStore
from omnicoreagent.core.memory_store.utils import normalize_content


def _missing_url(backend: str, variable: str, example: str) -> ValueError:
    # An error, not a fallback to memory: a durable store that quietly is not
    # one loses every run at the next restart (the maintainer's decision,
    # 2026-09-28).
    # Set but empty counts as missing: it built a store with no database,
    # which /ready called ready (the 0.5.0rc2 gate).
    return ValueError(
        f'MemoryRouter("{backend}") needs {variable} (e.g. {example}). '
        'Set it, or use MemoryRouter("in_memory") for a store that lasts only as '
        "long as this process."
    )


class MemoryRouter:
    def __init__(self, memory_store_type: str):
        self.memory_store_type = memory_store_type
        self.memory_store: Optional[AbstractMemoryStore] = None
        # The memory settings, applied again to a store that replaces this one.
        self._memory_config: tuple | None = None
        self.initialize_memory_store()

    def __str__(self):
        """Return a readable string representation of the MemoryRouter."""
        return f"MemoryRouter(type={self.memory_store_type}, store={type(self.memory_store).__name__})"

    def __repr__(self):
        """Return a detailed representation of the MemoryRouter."""
        return self.__str__()

    def set_memory_config(
        self,
        mode: str,
        value: int = None,
        summary_config: dict = None,
        summarize_fn: Callable = None,
    ) -> None:
        self._memory_config = (mode, value, summary_config, summarize_fn)
        self.memory_store.set_memory_config(mode, value, summary_config, summarize_fn)

    def initialize_memory_store(self):
        if self.memory_store_type == "in_memory":
            self.memory_store = InMemoryStore()
        elif self.memory_store_type == "sql":
            db_url = (os.environ.get("DATABASE_URL") or "").strip()
            if not db_url:
                raise _missing_url("sql", "DATABASE_URL", "sqlite:///./memory.db")
            else:
                DatabaseMessageStore = load_optional(
                    "SQL database memory",
                    "postgres",
                    lambda: __import__(
                        "omnicoreagent.core.memory_store.sql_db_memory",
                        fromlist=["DatabaseMessageStore"],
                    ).DatabaseMessageStore,
                )
                self.memory_store = DatabaseMessageStore(db_url=db_url)
        elif self.memory_store_type == "redis":
            redis_url = (os.environ.get("REDIS_URL") or "").strip()
            if not redis_url:
                raise _missing_url("redis", "REDIS_URL", "redis://localhost:6379/0")
            else:
                RedisMemoryStore = load_optional(
                    "Redis memory",
                    "redis",
                    lambda: __import__(
                        "omnicoreagent.core.memory_store.redis_memory",
                        fromlist=["RedisMemoryStore"],
                    ).RedisMemoryStore,
                )
                self.memory_store = RedisMemoryStore(redis_url=redis_url)
        elif self.memory_store_type == "mongodb":
            uri = (os.environ.get("MONGODB_URI") or "").strip()
            if not uri:
                raise _missing_url("mongodb", "MONGODB_URI", "mongodb://localhost:27017")
            else:
                db_name = os.environ.get("MONGODB_DB_NAME", "omnicoreagent")
                collection = os.environ.get("MONGODB_COLLECTION", "messages")
                MongoDb = load_optional(
                    "MongoDB memory",
                    "mongodb",
                    lambda: __import__(
                        "omnicoreagent.core.memory_store.mongodb",
                        fromlist=["MongoDb"],
                    ).MongoDb,
                )
                self.memory_store = MongoDb(
                    uri=uri, db_name=db_name, collection=collection
                )
        else:
            raise ValueError(
                "Invalid memory store type: "
                f"{self.memory_store_type}. Use one of: in_memory, sql, redis, mongodb"
            )

    async def close(self) -> None:
        """Close the store's connections (MongoDB, Redis, SQL). Call it when
        the router is no longer needed; whoever created it owns it."""
        store = self.memory_store
        close = getattr(store, "close", None) or getattr(store, "close_all", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    def switch_memory_store(self, memory_store_type: str):
        if memory_store_type != self.memory_store_type:
            previous_type, previous_store = self.memory_store_type, self.memory_store
            self.memory_store_type = memory_store_type
            try:
                self.initialize_memory_store()
            except Exception:
                # A store that cannot be built (no URL, no driver) leaves the
                # router as it was, not naming a store it does not have.
                self.memory_store_type, self.memory_store = previous_type, previous_store
                raise
            # The new store keeps the window and summary settings.
            if self._memory_config is not None:
                self.memory_store.set_memory_config(*self._memory_config)
            logger.info(f"Switched memory store to {memory_store_type}")
        else:
            logger.info(f"Memory store already set to {memory_store_type}")

    async def store_message(
        self,
        role: str,
        content: str,
        metadata: dict,
        session_id: str,
    ) -> None:
        if metadata is None:
            raise ValueError(
                "Metadata cannot be None. Please provide a valid metadata dictionary."
            )
        metadata = normalize_metadata(metadata)
        content = normalize_content(content)

        await self.memory_store.store_message(role, content, metadata, session_id)

    async def get_messages(
        self, session_id: str, agent_name: str = None
    ) -> list[dict[str, Any]]:
        messages = await self.memory_store.get_messages(session_id, agent_name)
        for message in messages:
            message["metadata"] = message.pop("msg_metadata", None)
        return messages

    async def clear_memory(
        self, session_id: str = None, agent_name: str = None
    ) -> None:
        await self.memory_store.clear_memory(session_id, agent_name)

    async def save_run_state(self, record: dict, expected_version: int | None) -> int:
        return await self.memory_store.save_run_state(record, expected_version)

    async def get_run_state(self, run_id: str) -> dict | None:
        return await self.memory_store.get_run_state(run_id)

    async def list_run_states(
        self, session_id: str | None = None, status: str | None = None, limit: int = 100
    ) -> list[dict]:
        return await self.memory_store.list_run_states(session_id, status, limit)

    async def claim_session(self, session_id: str, user_id: str) -> str:
        return await self.memory_store.claim_session(session_id, user_id)

    async def get_session(self, session_id: str) -> dict | None:
        return await self.memory_store.get_session(session_id)

    async def list_sessions(self, user_id: str, limit: int = 100) -> list[dict]:
        return await self.memory_store.list_sessions(user_id, limit)

    async def delete_session(self, session_id: str) -> None:
        await self.memory_store.delete_session(session_id)

    async def delete_finished_run_states(self, *, before: str, statuses: tuple[str, ...]) -> int:
        return await self.memory_store.delete_finished_run_states(before=before, statuses=statuses)

    async def delete_budget_state(self, key: str) -> None:
        return await self.memory_store.delete_budget_state(key)

    async def get_budget_state(self, key: str) -> dict | None:
        return await self.memory_store.get_budget_state(key)

    async def save_budget_state(self, state: dict, expected_version: int | None) -> int:
        return await self.memory_store.save_budget_state(state, expected_version)

    async def apply_budget_change(self, key: str, change: dict) -> dict:
        return await self.memory_store.apply_budget_change(key, change)

    @property
    def batches_budget_changes(self) -> bool:
        return bool(getattr(self.memory_store, "batches_budget_changes", False))

    async def apply_budget_changes(self, changes: list[tuple[str, dict]]) -> list[dict]:
        return await self.memory_store.apply_budget_changes(changes)

    async def get_budget_states(self, keys: list[str]) -> dict[str, dict | None]:
        return await self.memory_store.get_budget_states(keys)

    async def get_budget_grant_history(self, key: str) -> list[dict]:
        return await self.memory_store.get_budget_grant_history(key)

    async def list_budget_holds(self, key: str) -> list[dict]:
        return await self.memory_store.list_budget_holds(key)

    def get_memory_store_info(self) -> dict[str, Any]:
        """Get information about the current memory store."""
        return {
            "type": self.memory_store_type,
            "available": True,
            "store_class": type(self.memory_store).__name__,
        }

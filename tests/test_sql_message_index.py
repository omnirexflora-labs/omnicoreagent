"""The messages table: indexed by session, and quiet about what it holds.

Measured on PostgreSQL with 300,000 messages (2027-01-02): reading one session
took 36 ms and read the whole table; with the index it took 2 ms.
"""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import inspect

from omnicoreagent.core.memory_store.sql_db_memory import DatabaseMessageStore

INDEX = "ix_messages_session_timestamp"


def _indexes(path) -> set[str]:
    with sqlite3.connect(path) as db:
        return {row[1] for row in db.execute("PRAGMA index_list('messages')")}


def test_a_new_store_reads_a_session_by_its_index(tmp_path):
    path = tmp_path / "new.db"
    DatabaseMessageStore(db_url=f"sqlite:///{path}")

    assert INDEX in _indexes(path)
    with sqlite3.connect(path) as db:
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM messages"
            " WHERE status = 'active' AND session_id = 's' ORDER BY timestamp"
        ).fetchall()
    assert INDEX in str(plan) and "TEMP B-TREE" not in str(plan)


@pytest.mark.asyncio
async def test_a_store_made_by_an_older_version_gets_the_index_and_keeps_its_messages(tmp_path):
    path = tmp_path / "old.db"
    first = DatabaseMessageStore(db_url=f"sqlite:///{path}")
    first.set_memory_config("token_budget", 1000)
    await first.store_message("user", "hello", {"agent_name": "a"}, "s")
    await first.close()
    with sqlite3.connect(path) as db:
        db.execute(f"DROP INDEX {INDEX}")

    store = DatabaseMessageStore(db_url=f"sqlite:///{path}")
    store.set_memory_config("token_budget", 1000)

    assert INDEX in _indexes(path)
    assert [m["content"] for m in await store.get_messages("s", "a")] == ["hello"]


def test_a_database_that_refuses_the_index_still_serves(tmp_path, monkeypatch):
    from omnicoreagent.core.memory_store import sql_db_memory

    store = DatabaseMessageStore(db_url=f"sqlite:///{tmp_path / 'strict.db'}")
    engine = store._sql_manager.get_engine()
    with engine.begin() as connection:
        connection.exec_driver_sql(f"DROP INDEX {INDEX}")

    def refused(*_args, **_kwargs):
        raise PermissionError("must be owner of table messages")

    monkeypatch.setattr(sql_db_memory._MESSAGES_BY_SESSION, "create", refused, raising=False)
    warnings: list[str] = []
    monkeypatch.setattr(sql_db_memory.logger, "warning", lambda text: warnings.append(text))

    store._add_session_index(engine, inspect(engine))

    assert "long histories load slowly" in warnings[0]


@pytest.mark.asyncio
async def test_a_failed_write_does_not_repeat_the_message_in_its_error(tmp_path):
    """With a full disk, the server's 500 carried the failed statement with its
    values: the conversation itself."""
    path = tmp_path / "full.db"
    store = DatabaseMessageStore(db_url=f"sqlite:///{path}")
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TRIGGER full BEFORE INSERT ON messages"
            " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )

    with pytest.raises(Exception, match="disk full") as failure:
        await store.store_message("user", "my secret plan", {}, "s")

    assert "my secret plan" not in str(failure.value)

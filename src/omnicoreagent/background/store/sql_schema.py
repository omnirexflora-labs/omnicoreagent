"""The SQL task store's tables: a row per entity, indexed for its queries.

Each row keeps the entity itself as JSON text in ``data``; the columns beside
it are what the store filters, orders and locks by. Types are the portable
ones — text, integer, boolean, naive UTC timestamps — so the same schema is
created on SQLite, PostgreSQL and MySQL. Keys are bounded strings because
MySQL cannot index unbounded text.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TaskStoreTables:
    metadata: Any
    agents: Any
    tasks: Any
    schedules: Any
    runs: Any
    attempts: Any
    goals: Any
    agent_stops: Any
    lessons: Any
    notices: Any
    messages: Any


def build_tables(prefix: str = "") -> TaskStoreTables:
    from sqlalchemy import (
        Boolean,
        Column,
        DateTime,
        Index,
        Integer,
        MetaData,
        String,
        Table,
        Text,
    )
    from sqlalchemy.dialects.mysql import MEDIUMTEXT

    def key(name: str, **kwargs: Any) -> Column:
        return Column(name, String(255), **kwargs)

    metadata = MetaData()

    def named(name: str) -> str:
        return f"{prefix}{name}"

    agents = Table(
        named("background_agents"),
        metadata,
        key("agent_id", primary_key=True),
        Column("created_at", DateTime),
        Column("version", Integer, nullable=False),
        Column("data", Text, nullable=False),
    )

    tasks = Table(
        named("background_tasks"),
        metadata,
        key("task_id", primary_key=True),
        key("agent_id", nullable=False),
        Column("enabled", Boolean, nullable=False),
        Column("created_at", DateTime),
        Column("version", Integer, nullable=False),
        Column("data", Text, nullable=False),
        Index(named("background_tasks_agent"), "agent_id"),
    )

    schedules = Table(
        named("background_schedule_states"),
        metadata,
        key("task_id", primary_key=True),
        Column("next_due_at", DateTime),
        Column("paused", Boolean, nullable=False),
        Column("schedule_revision", Integer, nullable=False),
        Column("version", Integer, nullable=False),
        Column("data", Text, nullable=False),
        # What the scheduler asks for: the schedules that are due.
        Index(named("background_schedules_due"), "paused", "next_due_at"),
    )

    runs = Table(
        named("background_runs"),
        metadata,
        key("run_id", primary_key=True),
        key("task_id", nullable=False),
        key("agent_id", nullable=False),
        key("status", nullable=False),
        key("occurrence_id"),
        Column("queued_at", DateTime),
        Column("triggered_at", DateTime),
        Column("lease_expires_at", DateTime),
        Column("cancel_requested_at", DateTime),
        Column("version", Integer, nullable=False),
        Column("data", Text, nullable=False),
        # A claim reads queued runs in order; the overlap guard reads one
        # task's unfinished runs; a scheduled dispatch looks up its
        # occurrence; the lease sweeper reads what has expired.
        Index(named("background_runs_claim"), "status", "queued_at"),
        Index(named("background_runs_task_status"), "task_id", "status"),
        Index(named("background_runs_occurrence"), "task_id", "occurrence_id"),
        Index(named("background_runs_lease"), "lease_expires_at"),
    )

    attempts = Table(
        named("background_attempts"),
        metadata,
        key("attempt_id", primary_key=True),
        key("run_id", nullable=False),
        Column("attempt_number", Integer, nullable=False),
        Column("version", Integer, nullable=False),
        Column("data", Text, nullable=False),
        Index(named("background_attempts_run"), "run_id", "attempt_number"),
    )

    # Its status names the goals a worker looks after; its version is what a
    # save must match, so two workers never overwrite each other's progress.
    goals = Table(
        named("background_goals"),
        metadata,
        key("goal_id", primary_key=True),
        key("agent_id", nullable=False),
        key("status", nullable=False),
        key("parent_goal_id"),
        Column("created_at", DateTime),
        Column("version", Integer, nullable=False),
        Column("data", Text, nullable=False),
        Index(named("background_goals_status"), "status"),
        Index(named("background_goals_parent"), "parent_goal_id"),
    )

    agent_stops = Table(
        named("background_agent_stops"),
        metadata,
        key("agent_id", primary_key=True),
        Column("data", Text, nullable=False),
    )

    # All of one agent's in one row, with a version that a save must match. MySQL's
    # plain TEXT holds 64 KB, and a book can be longer.
    lessons = Table(
        named("background_lessons"),
        metadata,
        key("agent_id", primary_key=True),
        Column("version", Integer, nullable=False),
        Column("data", Text().with_variant(MEDIUMTEXT(), "mysql", "mariadb"), nullable=False),
    )

    notices = Table(
        named("background_notices"),
        metadata,
        key("notice_key", primary_key=True),
        Column("due_at", DateTime, nullable=False),
        Column("tries", Integer, nullable=False),
        Column("data", Text, nullable=False),
        Index(named("background_notices_due"), "due_at"),
    )

    messages = Table(
        named("background_messages"),
        metadata,
        key("message_id", primary_key=True),
        key("task_id", nullable=False),
        key("taken_by"),
        Column("sent_at", DateTime, nullable=False),
        Column("read_at", DateTime),
        Column("data", Text, nullable=False),
        # What a run asks before each step, and a worker every second.
        Index(named("background_messages_unread"), "read_at", "task_id"),
    )

    return TaskStoreTables(
        metadata=metadata,
        agents=agents,
        tasks=tasks,
        schedules=schedules,
        runs=runs,
        attempts=attempts,
        goals=goals,
        agent_stops=agent_stops,
        lessons=lessons,
        notices=notices,
        messages=messages,
    )

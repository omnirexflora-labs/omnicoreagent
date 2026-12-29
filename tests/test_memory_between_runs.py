"""Runs of one task know what the run before them did and left open.

Found building a small persistent agent on 0.8.2 (2026-12-29). It sent an
email, its process died before the result was saved, and the next wake-up sent
the email again, 20 times out of 20: each run knew only its own calls. A run was
not told why it woke either, that it woke two hours late, or that the last run
had failed.

`register_task(remember_between_runs=True)` joins the runs. `register_tool(check=)`
lets a tool say whether a lost call happened, so nobody has to be asked. Without
the option, a task runs exactly as it did.
"""

from __future__ import annotations

import warnings
import time
from datetime import datetime, timedelta, timezone

import pytest

from omnicoreagent import MemoryRouter, OmniCoreAgent
from omnicoreagent.background import BackgroundAgentManager, BackgroundRun, RunStatus
from omnicoreagent.background.between_runs import wake_up_note
from omnicoreagent.background.models import TriggerType
from omnicoreagent.background.run_helpers import build_run_context
from omnicoreagent.core.tools import uncertain_repeat
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from test_uncertain_repeat_asks import Script, call

ADA, BEN = {"email": "ada@example.com"}, {"email": "ben@example.com"}


def invite(call_id="c1", who=ADA):
    return [call(call_id, tool="invite", **who)]


class Mailbox:
    """What was sent, and how the next send behaves."""

    def __init__(self):
        self.sent: list[str] = []
        self.hang_at: set[int] = {1}
        self.checked: list[str] = []


async def _setup(*turns, check=None, remember=True, uncertain="ask", privacy=None, **task):
    box, tools = Mailbox(), ToolRegistry()

    @tools.register_tool("invite", description="Invites a reviewer.", check=check and check(box))
    def send_invite(email: str, note: str = "hello") -> dict:
        box.sent.append(email)
        if len(box.sent) in box.hang_at:
            time.sleep(0.5)  # the mail left, the answer did not come back in time
        return {"sent": email}

    agent = OmniCoreAgent(
        name="steward", system_instruction="x", local_tools=tools,
        model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "k"},
        agent_config={
            "guardrail_mode": "off", "enable_workspace_files": False,
            "governance_config": {"enabled": True, "uncertain_repeat": uncertain},
            **({"privacy_config": privacy} if privacy else {}),
        },
    )
    await agent.initialize()
    agent.llm_connection = Script(*turns)
    agent.agent.tool_call_timeout = 0.15
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.register_task(
        task_id="reviewers", agent_id="steward", query="Get people to review the docs.",
        schedule={"type": "manual"}, session_policy={"mode": "run"},
        **({"remember_between_runs": True} if remember else {}), **task,
    )
    return agent, manager, box


async def _wake(manager):
    return await manager.run_now("reviewers", wait=True, timeout_seconds=20)


def _asked(agent, index=-1):
    """What the model was sent on one of its calls."""
    return str(agent.llm_connection.calls[index])


@pytest.mark.asyncio
async def test_a_task_without_the_option_runs_as_it_always_has():
    agent, manager, box = await _setup(invite(), "sent?", invite(), "done", remember=False)

    await _wake(manager)
    second = await _wake(manager)

    assert second.status == RunStatus.COMPLETED
    assert box.sent == [ADA["email"]] * 2
    assert "Wake-up note" not in _asked(agent)
    assert build_run_context(second).endswith("in workspace files.\n\nGet people to review the docs.")
    assert "carried" not in await agent.get_run(second.run_id)


@pytest.mark.asyncio
async def test_the_next_run_asks_before_it_repeats_a_lost_call():
    agent, manager, box = await _setup(invite(), "sent?", invite(), "Ada is asked.")
    first = await _wake(manager)
    assert first.status == RunStatus.COMPLETED

    second = await _wake(manager)

    assert second.status == RunStatus.AWAITING_APPROVAL, "it sent the email again"
    assert box.sent == [ADA["email"]]
    assert 'invite {"email": "ada@example.com"}: nobody knows whether it happened' in _asked(agent)
    (approval,) = (await agent.get_run(second.run_id))["approvals"]
    assert "with the same arguments" in approval["reason"]
    assert "call in an earlier run, with the same arguments, may already" in approval["warning"]

    await agent.resolve_approval(second.run_id, approval["approval_id"], decision="deny", approver="alice")
    await manager.resume_run(second.run_id)
    assert (await manager.run_until_terminal(second.run_id, 20)).status == RunStatus.COMPLETED
    assert box.sent == [ADA["email"]]


@pytest.mark.asyncio
async def test_an_answer_settles_it_for_the_runs_after():
    agent, manager, box = await _setup(
        invite(), "sent?", invite(), "once more", invite(), "and again"
    )
    await _wake(manager)
    second = await _wake(manager)
    (approval,) = (await agent.get_run(second.run_id))["approvals"]
    await agent.resolve_approval(second.run_id, approval["approval_id"], decision="approve", approver="alice")
    await manager.resume_run(second.run_id)
    await manager.run_until_terminal(second.run_id, 20)

    third = await _wake(manager)

    assert third.status == RunStatus.COMPLETED, "asked a second time about one lost call"
    assert box.sent == [ADA["email"]] * 3
    assert "cut off" not in _asked(agent).split("Wake-up note")[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_an_answer_about_somebody_else_leaves_it_open_for_the_runs_after(decision):
    agent, manager, box = await _setup(
        invite(), "sent?", invite(who=BEN), "ben", invite(who={"email": "cy@example.com"}), "cy", invite(), "x"
    )
    await _wake(manager)
    second = await _wake(manager)
    (approval,) = (await agent.get_run(second.run_id))["approvals"]
    await agent.resolve_approval(second.run_id, approval["approval_id"], decision=decision, approver="alice")
    await manager.resume_run(second.run_id)
    await manager.run_until_terminal(second.run_id, 20)

    third, fourth = await _wake(manager), await _wake(manager)

    assert third.status == RunStatus.COMPLETED, "asked a second time about somebody else"
    assert fourth.status == RunStatus.AWAITING_APPROVAL, "Ada was invited again"
    assert box.sent.count(ADA["email"]) == 1 and box.sent[-1] == "cy@example.com"


@pytest.mark.asyncio
async def test_a_run_that_does_not_touch_it_passes_it_on():
    agent, manager, box = await _setup(
        invite(), "sent?", "nothing to do today", "nor today", invite(), "done"
    )
    for _ in range(3):
        assert (await _wake(manager)).status == RunStatus.COMPLETED

    fourth = await _wake(manager)

    assert fourth.status == RunStatus.AWAITING_APPROVAL
    assert box.sent == [ADA["email"]]


@pytest.mark.asyncio
async def test_a_run_cancelled_before_it_started_does_not_lose_it():
    agent, manager, box = await _setup(invite(), "sent?", invite(), "done")
    await _wake(manager)
    dropped = await manager.run_now("reviewers")
    await manager.cancel_run(dropped.run_id)

    assert (await _wake(manager)).status == RunStatus.AWAITING_APPROVAL
    assert box.sent == [ADA["email"]]


@pytest.mark.asyncio
async def test_a_check_that_says_yes_refuses_the_repeat_and_asks_nobody():
    agent, manager, box = await _setup(
        invite(), "sent?", invite(), "Ada has it.",
        check=lambda box: lambda email: email in box.sent,
    )
    await _wake(manager)

    second = await _wake(manager)

    assert second.status == RunStatus.COMPLETED
    assert box.sent == [ADA["email"]]
    assert 'invite {"email": "ada@example.com"}: it did happen' in _asked(agent)
    assert "was already done" in _asked(agent)
    assert (await agent.get_run(second.run_id))["approvals"] == []


@pytest.mark.asyncio
async def test_with_skip_other_work_is_refused_for_one_run_only():
    """A goal lasts for weeks: Ben's daily mail, asked for just after Ada's was
    lost, would never have gone again."""
    agent, manager, box = await _setup(
        invite(), invite("c2", BEN), "one", invite("c3", BEN), invite("c4"), "two", uncertain="skip"
    )
    await manager.goals.create("g", outcome="Reviewed", created_by="amy")
    for _ in range(2):
        run = await manager.run_now("goal.g", wait=True)
        assert run.status == RunStatus.COMPLETED
    assert box.sent == [ADA["email"], BEN["email"]]


@pytest.mark.asyncio
async def test_a_goal_says_which_of_its_lost_calls_a_check_found():
    """It listed as unknown what the check had confirmed."""
    agent, manager, box = await _setup(
        invite(), invite("c2", BEN), "sent?", check=lambda box: lambda email: email in box.sent[:1] or None
    )
    box.hang_at = {1, 2}
    await manager.goals.create("g", outcome="Reviewed", created_by="amy")
    await manager.run_now("goal.g", wait=True)
    lost = (await manager.goals.get("g")).lost
    assert [(call["arguments"], call.get("happened")) for call in lost] == [
        (ADA, True), (BEN, None),
    ]


@pytest.mark.asyncio
async def test_a_check_that_says_no_lets_it_run():
    async def never_sent(email):
        return False

    agent, manager, box = await _setup(
        invite(), "sent?", invite(), "sent now", check=lambda box: never_sent
    )
    await _wake(manager)

    second = await _wake(manager)

    assert second.status == RunStatus.COMPLETED
    assert box.sent == [ADA["email"]] * 2
    assert "it did not happen" in _asked(agent)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, "yes", RuntimeError("mail server down")])
async def test_a_check_that_cannot_tell_leaves_the_question_to_a_person(answer):
    def cannot_tell(email):
        if isinstance(answer, Exception):
            raise answer
        return answer

    agent, manager, box = await _setup(
        invite(), "sent?", invite(), "done", check=lambda box: cannot_tell
    )
    await _wake(manager)

    assert (await _wake(manager)).status == RunStatus.AWAITING_APPROVAL
    assert box.sent == [ADA["email"]]


@pytest.mark.asyncio
async def test_another_reviewer_is_invited_once_the_check_settled_the_first():
    agent, manager, box = await _setup(
        invite(), "sent?", invite(who=BEN), "Ben is asked.",
        check=lambda box: lambda email: email in box.sent,
    )
    await _wake(manager)

    assert (await _wake(manager)).status == RunStatus.COMPLETED
    assert box.sent == [ADA["email"], BEN["email"]]


@pytest.mark.asyncio
async def test_a_check_settles_a_call_lost_in_the_same_run():
    agent, manager, box = await _setup(
        invite("c1"), invite("c2"), "Ada has it.",
        check=lambda box: lambda email: email in box.sent, remember=False,
    )

    only = await _wake(manager)

    assert only.status == RunStatus.COMPLETED
    assert box.sent == [ADA["email"]]
    assert "was already done" in _asked(agent)


@pytest.mark.asyncio
async def test_a_check_is_never_asked_about_arguments_the_privacy_filter_changed():
    """The saved arguments read [EMAIL] by then. Asked about those, a check
    says "never sent", and the real address is written to twice."""
    asked = []

    def was_sent(email):
        asked.append(email)
        return False

    agent, manager, box = await _setup(
        invite(), "sent?", invite(), "done", check=lambda box: was_sent,
        privacy={"redact_memory": True},
    )
    first = await _wake(manager)
    record = str((await agent.get_run(first.run_id))["context"])
    assert ADA["email"] not in record, "the filter did not run; this test proves nothing"

    second = await _wake(manager)

    assert asked == []
    assert second.status == RunStatus.AWAITING_APPROVAL
    assert box.sent == [ADA["email"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,sent", [("skip", 1), ("off", 2)])
async def test_the_agents_own_setting_still_decides(mode, sent):
    agent, manager, box = await _setup(
        invite(), "sent?", invite(), "done", uncertain=mode
    )
    await _wake(manager)

    assert (await _wake(manager)).status == RunStatus.COMPLETED
    assert len(box.sent) == sent


def test_a_check_that_asks_for_something_its_tool_does_not_take_is_refused_at_once():
    tools = ToolRegistry()
    with pytest.raises(ValueError, match="check of tool 'invite' asks for address"):

        @tools.register_tool("invite", check=lambda address: True)
        def invite_reviewer(email: str) -> dict:
            return {}

    with pytest.raises(TypeError, match="must be a function"):
        tools.register_tool("invite", check="was_invited")(lambda email: {})


@pytest.mark.asyncio
async def test_runs_side_by_side_have_no_run_before_them():
    with pytest.raises(ValueError, match="needs one run at a time"):
        await _setup(overlap_policy="allow_parallel")
    _, manager, _ = await _setup()
    with pytest.raises(ValueError, match="needs one run at a time"):
        await manager.update_task("reviewers", {"overlap_policy": "allow_parallel"})


def test_the_carried_list_is_bounded(monkeypatch):
    import asyncio

    monkeypatch.setattr(uncertain_repeat, "CARRY_AT_MOST", 3)
    record = {
        "run_id": "r9",
        "tool_calls": [
            {"tool_call_id": f"c{i}", "tool_name": "invite", "provider": "local", "outcome": "unknown"}
            for i in range(5)
        ],
    }
    left = asyncio.run(uncertain_repeat.unsettled_calls(record, None))
    assert [item["tool_call_id"] for item in left] == ["r9/c2", "r9/c3", "r9/c4"]


NOW = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)


def _run(trigger=TriggerType.INTERVAL, due=None, **fields):
    return BackgroundRun(
        task_id="t", agent_id="a", query_snapshot="q", session_id="s", workspace_path="w",
        trigger_type=trigger, due_at=due, **fields,
    )


@pytest.mark.parametrize(
    "run,says",
    [
        (_run(due=NOW - timedelta(seconds=5)), "Your schedule started this run, due at 2026-12-29 09:59 UTC."),
        (_run(due=NOW - timedelta(hours=2, minutes=5)), "due at 2026-12-29 07:55 UTC: it is 2 hours late."),
        (_run(due=NOW - timedelta(days=1)), "it is 1 day late."),
        (_run(TriggerType.MANUAL), "You were asked to run now."),
        (_run(TriggerType.EVENT, metadata={"event": {"topic": "docs.changed"}}), "An event started this run (docs.changed)."),
    ],
)
def test_the_note_says_why_it_woke_and_how_late(run, says):
    note = wake_up_note(run, None, [], NOW)
    assert says in note
    assert "This is the first run of this task." in note


@pytest.mark.parametrize(
    "ended,says",
    [
        ({"status": RunStatus.COMPLETED, "result_preview": "Three\nsaid yes."}, "completed at 2026-12-28 10:00 UTC. Its answer: Three said yes."),
        ({"status": RunStatus.FAILED, "error": "The model was down"}, "failed at 2026-12-28 10:00 UTC: The model was down."),
        ({"status": RunStatus.TIMEOUT, "error": ""}, "ran out of time at 2026-12-28 10:00 UTC."),
        ({"status": RunStatus.CANCELLED, "error": "cancelled"}, "was cancelled at 2026-12-28 10:00 UTC."),
    ],
)
def test_the_note_says_how_the_last_run_ended(ended, says):
    previous = _run(finished_at=NOW - timedelta(days=1), **ended)
    assert says in wake_up_note(_run(), previous, [], NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize("memory, warned", [(None, True), ("sql", False)])
async def test_a_saved_task_with_an_agent_that_forgets_is_warned_about(
    tmp_path, monkeypatch, memory, warned
):
    """The first example of the goals page was set up like that, and nothing said
    that a crash would make it send an email twice (the 2026-12-29 review). Said
    in the log alone, a plain program never showed it."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/memory.db")
    agent = OmniCoreAgent(
        name="steward", system_instruction="x",
        model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "k"},
        **({"memory_router": MemoryRouter(memory)} if memory else {}),
    )
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path}/tasks.db"}
    manager = BackgroundAgentManager(task_store=store)
    await manager.register_agent("steward", agent)

    def count(seen):
        return sum("keeps its memory in this process" in str(item.message) for item in seen)

    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        await manager.register_task(
            task_id="plain", agent_id="steward", query="q", schedule={"type": "manual"}
        )
        assert count(seen) == 0
        await manager.goals.create("g", outcome="x")
        await manager.goals.create("h", outcome="y")
        assert count(seen) == int(warned)
        # And at each start, not only when the goal is set.
        after = BackgroundAgentManager(task_store=store)
        await after.register_agent("steward", agent, replace=True)
        assert count(seen) == 2 * int(warned)

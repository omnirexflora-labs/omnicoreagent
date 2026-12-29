"""The model call that summarizes a session's history is a call like any other.

Found building a small persistent agent on 0.8.2 (2026-12-29), whose wake-ups
share a session and summarize it:

- no budget saw the summary: with a session limit of 6 model calls the agent
  made 10, and a trace showed 8 of the 13 requests the provider got;
- a summary that failed, or came back empty, took the place of the older
  messages for good, so the agent forgot them.

The call is now traced and charged. Where the budget cannot cover it the run
goes on with the recent messages, and the older ones stay for the next try.
"""

from __future__ import annotations

import asyncio

import pytest

from omnicoreagent.core.budgets import BudgetScope
from omnicoreagent.core.model_protocol import ModelTurn
from test_budget_enforcement import CALL_COST, PricedModel, _agent, _events, _usage

WINDOW = {
    "memory_config": {
        "mode": "sliding_window",
        "value": 4,
        "summary": {"enabled": True, "retention_policy": "keep"},
    }
}


class Conversing(PricedModel):
    """Answers turns and summaries differently, and keeps what it was sent."""

    def __init__(self, summary="the code word is heron", **kwargs):
        super().__init__(**kwargs)
        self.summary = summary
        self.turns_seen: list[list] = []
        self.summaries_asked = 0
        self.to_summarize = ""

    async def llm_call(self, messages, tools=None, **kwargs):
        text = str(messages[-1]["content"] if isinstance(messages[-1], dict) else messages[-1].content)
        if text.startswith("Here is the conversation history to summarize"):
            self.summaries_asked += 1
            self.to_summarize = text
            if isinstance(self.summary, Exception):
                raise self.summary
            self.turns = [ModelTurn(content=self.summary)]
        else:
            self.turns_seen.append([str(m["content"] if isinstance(m, dict) else m.content) for m in messages])
            self.turns = [ModelTurn(content="ok")]
        return await super().llm_call(messages, tools, **kwargs)


async def _talk(agent, count, *, start=0, session_id="s"):
    results = []
    for number in range(start, start + count):
        results.append(await agent.run(f"fact {number}", session_id=session_id))
        await asyncio.sleep(0.02)  # the store saves a summary in the background
    return results


@pytest.mark.asyncio
async def test_a_summary_is_charged_to_the_budgets_and_shown_in_the_trace():
    model = Conversing()
    limits = [{"meter": "model_calls", "limit": 100}, {"meter": "model_cost_usd", "limit": 100}]
    agent = await _agent(model, budgets={"session": limits}, **WINDOW)

    results = await _talk(agent, 5)

    assert model.summaries_asked >= 1
    spent = await _usage(agent, BudgetScope.SESSION, "s")
    assert spent["model_calls"] == model.calls, "every request the provider got was counted"
    assert spent["model_cost_usd"] == pytest.approx(model.calls * CALL_COST)
    trace = await agent.telemetry_store.get_trace(results[-1]["trace_id"])
    assert [c.metadata["purpose"] for c in _events(trace, "model_call")] == ["context_summary", "agent_turn"]


@pytest.mark.asyncio
async def test_a_limit_holds_with_summaries_on():
    model = Conversing()
    agent = await _agent(
        model, budgets={"session": [{"meter": "model_calls", "limit": 6}]}, **WINDOW
    )

    results = await _talk(agent, 8)

    assert model.calls == 6, "the limit is what the provider was asked, summaries included"
    assert results[-1]["status"] == "awaiting_budget"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit",
    [
        {"meter": "model_calls", "limit": 1},
        {"meter": "model_cost_usd", "limit": 0.25},
    ],
)
async def test_a_budget_too_small_for_the_summary_answers_from_the_recent_messages(limit):
    """A per-request budget that covers the answer worked with summaries on
    before they were counted; it must not start to pause every run."""
    model = Conversing()
    agent = await _agent(model, budgets={"request": [limit]}, **WINDOW)

    results = await _talk(agent, 5)

    assert [r["status"] for r in results] == ["success"] * 5
    assert model.summaries_asked == 0
    assert "fact 3" in str(model.turns_seen[-1]) and "fact 0" not in str(model.turns_seen[-1])
    record = await agent.get_run(results[-1]["run_id"])
    assert not record.get("budget_requests"), "nobody is asked for a budget to summarize"
    trace = await agent.telemetry_store.get_trace(results[-1]["trace_id"])
    assert _events(trace, "budget_exhausted") == [] and _events(trace, "model_error") == []
    # Nothing was lost: with a budget that fits, the summary covers them.
    stored = await agent.memory_router.memory_store.get_messages("s")
    assert "fact 0" not in str(stored)  # the window
    agent.memory_router.memory_store.memory_config = {"mode": "none", "value": None}
    assert "fact 0" in str(await agent.memory_router.get_messages("s"))


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", ["", RuntimeError("provider down")], ids=["empty", "failed"])
async def test_a_summary_that_fails_does_not_erase_what_it_was_to_summarize(summary):
    model = Conversing(summary=summary)
    agent = await _agent(model, **WINDOW)

    results = await _talk(agent, 4)
    assert model.summaries_asked >= 1
    assert [r["status"] for r in results] == ["success"] * 4

    model.summary = "facts 0 to 2"
    await _talk(agent, 1, start=4)

    assert "fact 0" in model.to_summarize, "the next try still had the oldest message"
    assert "facts 0 to 2" in str(model.turns_seen[-1])


@pytest.mark.asyncio
async def test_reading_a_session_outside_a_run_still_summarizes():
    model = Conversing()
    agent = await _agent(model, **WINDOW)
    await _talk(agent, 2)
    asked = model.summaries_asked
    agent.memory_router.memory_store.memory_config = {"mode": "sliding_window", "value": 2}

    messages = await agent.memory_router.get_messages("s")

    assert model.summaries_asked == asked + 1
    assert "heron" in str(messages)

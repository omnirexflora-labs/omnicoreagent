"""A lesson is kept only when the agent did clearly better with it, in practice on
finished runs (core/learning.py)."""

from __future__ import annotations

import os
import random

import pytest

from omnicoreagent.core.budgets import BudgetLedger, budget_key
from omnicoreagent.core.learning import Learning, clearly_better, fingerprint, luck_of, try_lesson
from omnicoreagent.core.skills.lessons import LearnedSkill
from test_practice import DATE, Clerk, _agent, _worked
from test_run_state import BACKENDS

CALLS = [{"meter": "model_calls", "limit": 1000}]


def gave_the_date(run):
    (order,) = run.called("lookup")
    return order.result["delivery_date"] in run.answer


async def _past(agent, count=10, session="s"):
    return [await _worked(agent, f"where is order 5? ({n})", session=f"{session}{n}") for n in range(count)]


def _learning(measure=gave_the_date, **options):
    return Learning(**{"measure": measure, "budget": CALLS, **options})


# --- the answer -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(BACKENDS))
async def test_a_lesson_that_helps_is_better_and_nothing_real_happens(kind, tmp_path):
    session = f"s_{os.urandom(4).hex()}_"
    agent, real = await _agent(store=BACKENDS[kind](tmp_path))
    past = await _past(agent, session=session)
    did = list(real)
    result = await try_lesson(agent, DATE, past, learning=_learning(), came_from=[past[0]["run_id"]], lesson_id=session)
    assert result.better and result.finished and result.why == "Clearly better: 100% right with it, 0% without"
    assert (result.without, result.with_it, result.practice_runs) == (0.0, 1.0, 40)
    assert len({work.run_id for work in result.works}) == 10 and result.tokens > 0
    assert real == did


@pytest.mark.asyncio
async def test_a_lesson_that_does_nothing_is_not_and_the_test_ends_early():
    agent, _ = await _agent()
    past = await _past(agent)
    useless = LearnedSkill("be-kind", "Always", "Be kind.")
    result = await try_lesson(agent, useless, past, learning=_learning())
    assert result.finished and not result.better and result.why.startswith("Not clearly better: 0% right with it, 0% without")
    assert result.practice_runs < 40, "it went on although nothing could change the answer"


@pytest.mark.asyncio
async def test_a_lesson_that_breaks_what_always_worked_is_dropped_at_once():
    agent, _ = await _agent()
    past = await _past(agent)
    result = await try_lesson(agent, DATE, past, learning=_learning(lambda run: "Friday" not in run.answer))
    assert not result.better and result.practice_runs == 4 and "always went right now always goes wrong" in result.why


@pytest.mark.asyncio
async def test_a_lesson_that_ends_runs_badly_counts_against_it():
    """More steps than allowed is wrong, whatever the function would say."""
    def odd(messages):
        if "name: give-the-date" in str(messages[0]["content"]):
            return [(f"c{len(messages)}", "send", {"to": "ada", "text": str(len(messages))})]
        return None

    agent, _ = await _agent(max_steps=6)
    past = await _past(agent)
    agent.llm_connection = Clerk(odd)
    result = await try_lesson(agent, DATE, past, learning=_learning(lambda run: True))
    assert not result.better and result.with_it == 0.0 and result.without == 1.0


# --- luck -----------------------------------------------------------------------------


def test_luck_is_told_from_a_difference():
    always, never = (1.0, 1.0), (0.0, 0.0)
    assert luck_of([(always, never)] * 4) == pytest.approx((1 / 6) ** 4)
    assert luck_of([(always, always)] * 10) == pytest.approx(1.0)
    assert clearly_better([(always, never)] * 4 + [(always, always)] * 6)
    assert not clearly_better([(always, never)] + [(always, always)] * 9)
    assert not clearly_better([(always, never)] * 9 + [(never, always)]), "one thing always went right, and now never"
    assert not clearly_better([(never, always)] * 10) and not clearly_better([])
    assert clearly_better([((0.8, 0.9), (0.5, 0.4))] * 10) and not clearly_better([((0.8, 0.5), (0.5, 0.8))] * 10)


@pytest.mark.parametrize("right", [0.3, 0.6, 0.9])
def test_a_useless_lesson_is_kept_about_as_often_as_said(right):
    chance = random.Random(4)

    def runs():
        return tuple(float(chance.random() < right) for _ in range(2))

    kept = sum(clearly_better([(runs(), runs()) for _ in range(10)]) for _ in range(1500))
    assert kept / 1500 <= 0.05


# --- which work, and what can't be judged -----------------------------------------------


@pytest.mark.asyncio
async def test_at_most_half_of_the_work_is_where_the_lesson_came_from():
    agent, _ = await _agent()
    past = await _past(agent, 12)
    own = [record["run_id"] for record in past[:8]]
    few = await try_lesson(agent, DATE, past, learning=_learning(), came_from=own)
    assert not few.finished and "needs 10 finished runs, and 9 can be used" in few.why and few.practice_runs == 0
    past += await _past(agent, 1, session="more")
    result = await try_lesson(agent, DATE, past, learning=_learning(), came_from=own)
    assert result.better and sum(work.run_id in own for work in result.works) == 5


@pytest.mark.asyncio
async def test_work_that_cannot_be_judged_is_passed_over_and_said():
    agent, _ = await _agent()
    past = await _past(agent, 14)
    result = await try_lesson(agent, DATE, past, learning=_learning(
        lambda run: None if "(3)" in run.request or "(5)" in run.request else gave_the_date(run)))
    assert result.better and not {past[3]["run_id"], past[5]["run_id"]} & {w.run_id for w in result.works}

    def broken(run):
        raise KeyError("delivery_dat")

    saved = {}
    result = await try_lesson(agent, DATE, past, learning=_learning(broken), saved=saved)
    assert not result.finished and not result.better and "measure failed with KeyError" in result.why
    assert saved == {}, "what failed today may be right tomorrow"
    result = await try_lesson(agent, DATE, past, learning=_learning(lambda run: 7))
    assert not result.finished and "measure failed with ValueError" in result.why


@pytest.mark.asyncio
async def test_a_lesson_that_leaves_the_record_is_not_kept():
    def odd(messages):
        done = [m for m in messages if m["role"] == "tool"]
        if "name: give-the-date" not in str(messages[0]["content"]):
            return None
        return [("c1", "lookup", {"order": "99"})] if not done else "It comes on Friday"

    agent, _ = await _agent()
    past = await _past(agent, 14)
    agent.llm_connection = Clerk(odd)
    result = await try_lesson(agent, DATE, past, learning=_learning(lambda run: "Friday" in run.answer))
    assert not result.better and not result.finished and "no answer for" in result.why


@pytest.mark.asyncio
async def test_measure_can_be_async_and_say_how_right_it_was():
    async def measure(run):
        return 0.9 if "Friday" in run.answer else 0.4

    agent, _ = await _agent()
    result = await try_lesson(agent, DATE, await _past(agent), learning=_learning(measure))
    assert result.better and (result.without, result.with_it) == (0.4, 0.9)


# --- what it costs ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["the lesson's", "the month's"])
async def test_when_the_money_runs_out_the_lesson_is_not_kept(which):
    agent, _ = await _agent()
    past = await _past(agent)
    low = [{"meter": "model_calls", "limit": 30}]
    learning = _learning(budget=low) if which == "the lesson's" else _learning(budget_per_month=low)
    result = await try_lesson(agent, DATE, past, learning=learning, lesson_id="one")
    assert not result.better and not result.finished and "budget ran out" in result.why
    ledger = BudgetLedger(agent.memory_router)
    month = budget_key("goal", "learning:support", "month")
    assert (await ledger.usage(budget_key("goal", "lesson:support:one", "total")))["model_calls"] <= 30
    if which == "the month's":
        assert (await ledger.usage(month))["model_calls"] == 30
        again = await try_lesson(agent, DATE, past, learning=learning, lesson_id="two")
        assert not again.finished and again.practice_runs == 1, "another lesson has what is left of the month: nothing"


@pytest.mark.asyncio
async def test_a_model_without_a_price_needs_another_limit():
    agent, _ = await _agent()
    past = await _past(agent)
    dollars = [{"meter": "model_cost_usd", "limit": 2.0}]
    result = await try_lesson(agent, DATE, past, learning=_learning(budget=dollars))
    assert not result.finished and result.practice_runs == 0 and "no known price" in result.why
    agent.llm_connection = Clerk(price=0.001)
    result = await try_lesson(agent, DATE, past, learning=_learning(budget=dollars))
    assert result.better and result.cost_usd > 0


@pytest.mark.asyncio
async def test_the_runs_without_a_lesson_are_done_once():
    agent, _ = await _agent()
    past, saved = await _past(agent), {}
    first = await try_lesson(agent, DATE, past, learning=_learning(), saved=saved)
    second = await try_lesson(agent, DATE, past, learning=_learning(), saved=saved)
    assert (first.practice_runs, second.practice_runs, second.better) == (40, 20, True)
    agent.system_instruction = "Answer questions about orders, and briefly."
    assert (await try_lesson(agent, DATE, past, learning=_learning(), saved=saved)).practice_runs == 40


@pytest.mark.asyncio
async def test_an_agent_reads_the_same_in_every_process_until_it_changes():
    (one, _), (same, _) = await _agent(), await _agent()
    learning = _learning()
    assert fingerprint(one, learning) == fingerprint(same, learning)
    same.model_config = {**same.model_config, "api_key": "another"}
    assert fingerprint(one, learning) == fingerprint(same, learning), "a new key is no new agent"
    for change in ({"model_config": {**one.model_config, "model": "gpt-5.4"}}, {"system_instruction": "y"}):
        other, _ = await _agent()
        for name, value in change.items():
            setattr(other, name, value)
        assert fingerprint(other, learning) != fingerprint(one, learning)
    assert fingerprint(one, _learning(lambda run: True)) != fingerprint(one, learning)


@pytest.mark.asyncio
async def test_a_model_that_is_down_says_nothing_about_the_lesson():
    agent, _ = await _agent()
    past = await _past(agent)

    def fails(messages):
        raise RuntimeError("503")

    agent.llm_connection = Clerk(fails)
    result = await try_lesson(agent, DATE, past, learning=_learning())
    assert not result.finished and not result.better and "The model failed" in result.why and result.practice_runs == 1


def test_a_mistake_in_the_settings_is_said_at_once():
    for wrong, why in (
        ({"measure": None}, "measure"), ({"budget": []}, "budget"), ({"budget": None}, "budget"),
        ({"works": 1}, "too few"), ({"works": 0}, "too few"), ({"times": 0}, "times"), ({"works": 4, "times": 1}, "too few"),
        ({"budget": [{"meter": "model_calls", "limit": 5, "window": "day"}]}, "window"),
        ({"budget": [{"meter": "dollars", "limit": 5}]}, "meter"),
    ):
        with pytest.raises(ValueError, match=why):
            _learning(**wrong)
    assert _learning(budget={"meter": "model_calls", "limit": 5}).budget[0].on_exhausted == "terminate"

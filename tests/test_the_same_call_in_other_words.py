"""A lost call that is made again in other words is asked about again.

An email to Ada was cut off, a person said no to sending it again, and "Hello
Ada" went out in place of "Hi Ada" with no question (the second review,
2026-12-29): only equal arguments counted as the same call. With
``uncertain_repeat="skip"`` asking twice was enough.
"""

from __future__ import annotations

import asyncio

import pytest

from omnicoreagent.core.likeness import closest, likeness, may_repeat
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from test_goals import _agent
from test_uncertain_repeat_asks import call

ADA = {"to": "ada", "body": "Hi Ada, the drill is due back."}
AGAIN = {"to": "ada", "body": "Hello Ada, the drill is due back."}
BEN = {"to": "ben", "body": "Hi Ben, the drill is due back."}
CY = {"to": "cy", "body": "Hi Cy, the drill is due back."}


async def _talk(lost, asked, answers=(), *, first=(), check=None, **governance):
    """Loses the calls of one turn, then makes the others one by one. Returns
    what was sent and what a person was asked."""
    tools, sent, questions = ToolRegistry(), [], []

    @tools.register_tool("send", check=check)
    async def send(to: str, body: str = "") -> dict:
        """Sends an email."""
        sent.append({"to": to, **({"body": body} if body else {})})
        if len(first) < len(sent) <= len(first) + len(lost):
            await asyncio.sleep(30)
        if to == "boom":
            raise RuntimeError("no such address")
        return {}

    agent = await _agent(
        *([call(f"f{n}", tool="send", **arguments)] for n, arguments in enumerate(first)),
        [call(f"l{n}", tool="send", **arguments) for n, arguments in enumerate(lost)],
        *([call(f"c{n}", tool="send", **arguments)] for n, arguments in enumerate(asked)), "done",
        tools=tools, tool_call_timeout=2, governance_config={"enabled": True, **governance},
    )
    answers = list(answers)
    result = await agent.run("write to them")
    while result["status"] == "awaiting_approval":
        (approval,) = result["approvals"]
        questions.append(approval)
        answer = answers.pop(0)
        await agent.resolve_approval(
            result["run_id"], approval["approval_id"], approver="amy",
            decision="deny" if answer == "no" else "approve",
            **({"arguments": answer} if isinstance(answer, dict) else {}),
        )
        result = await agent.resume(result["run_id"])
    assert result["status"] == "success" and not answers, "asked less than expected"
    return sent[len(first) + len(lost):], questions


@pytest.mark.asyncio
async def test_after_a_no_the_same_in_other_words_is_asked_about():
    sent, questions = await _talk([ADA], [ADA, AGAIN, AGAIN], ["no", "no"])
    assert sent == []
    assert ADA["body"] in questions[1]["reason"], "it names the lost one"
    assert "Somebody already said no" in questions[1]["reason"]


@pytest.mark.asyncio
async def test_other_work_that_looks_like_it_is_asked_about_once():
    """The reminders have one text. Once Ben's is known to be other work, a
    text like his says nothing, and only Ada's name still does."""
    sent, questions = await _talk([ADA], [BEN, CY, {**CY, "to": "dan"}, AGAIN], ["yes", "no"])
    assert [item["to"] for item in sent] == ["ben", "cy", "dan"]
    assert [item["arguments"]["to"] for item in questions] == ["ben", "ada"]


@pytest.mark.asyncio
@pytest.mark.parametrize("again", [AGAIN, {**ADA, "to": "ada", "body": "Reminder: please bring our tool"}])
async def test_with_skip_the_lost_call_and_the_first_after_it_never_run(again):
    """As on 0.8.2: the first other call is the likeliest second try."""
    sent, _ = await _talk([ADA], [again, again, ADA, ADA, again], uncertain_repeat="skip")
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Hi {}, the drill is due back.", "Rent for {} 2027"])
async def test_with_skip_other_work_goes_on_though_it_looks_alike(text):
    """A guess about words stopped every other month's rent, with nobody there
    to see it."""
    ada, *others = [{"to": "x", "body": text.format(name)} for name in ("Ada", "Ben", "Cy", "Dan", "Eve")]
    sent, _ = await _talk([ada], [*others, ada], uncertain_repeat="skip")
    assert sent == others[1:]


@pytest.mark.asyncio
async def test_what_was_sent_before_says_nothing_of_a_second_try():
    """A welcome mail to Ada came first, and her address told nothing any more."""
    sent, questions = await _talk([ADA], [ADA, {**ADA, "body": "Reminder: please bring our tool"}], ["no", "no"], first=[{"to": "ada", "body": "Welcome!"}])
    assert sent == [] and len(questions) == 2


@pytest.mark.asyncio
async def test_what_a_person_let_through_is_other_work_though_it_failed():
    boom = {**ADA, "to": "boom"}
    sent, questions = await _talk([ADA], [boom, {**ADA, "to": "cy"}], ["yes"])
    assert [item["to"] for item in sent] == ["boom", "cy"] and len(questions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ask", "skip"])
async def test_a_check_that_found_it_done_is_asked_about_other_words_too(mode):
    """"Could you review our docs?" went to Ada, whose invitation the check had
    just found sent."""
    sent, questions = await _talk(
        [{"to": "ada", "body": "hi"}],
        [{"to": "ada", "body": "Could you review our docs?"}, {"to": "ada"}, {"to": "ben", "body": "hi"}],
        check=lambda to: to == "ada", uncertain_repeat=mode,
    )
    assert sent == [{"to": "ben", "body": "hi"}] and questions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ask", "skip"])
async def test_a_check_drops_nobody_elses_work(mode):
    """They looked alike, and were refused as done already: Ben and the others
    were never invited, and only January's rent was paid."""
    asked = [{"to": f"{name}@acme.com.ng", "body": f"Rent for {month} 2027"}
             for name, month in (("ada", "February"), ("ben", "January"), ("chi", "March"))]
    lost = {"to": "ada@acme.com.ng", "body": "Rent for January 2027"}
    sent, questions = await _talk(
        [lost], [*asked, lost], check=lambda to, body: {"to": to, "body": body} == lost, uncertain_repeat=mode
    )
    assert sent == asked and questions == []


@pytest.mark.asyncio
async def test_with_skip_nothing_the_check_can_not_tell_apart_is_sent():
    sent, _ = await _talk(
        [ADA], [AGAIN, AGAIN, ADA], uncertain_repeat="skip",
        check=lambda to, body: True if body == ADA["body"] else None,
    )
    assert sent == []


@pytest.mark.asyncio
async def test_where_the_check_can_not_say_a_person_is_asked():
    sent, questions = await _talk(
        [ADA], [AGAIN, BEN], ["no", "yes"],
        check=lambda to, body: True if body == ADA["body"] else None,
    )
    assert [item["to"] for item in sent] == ["ben"] and len(questions) == 2


@pytest.mark.asyncio
async def test_the_question_names_the_nearest_lost_call_and_the_others():
    sent, questions = await _talk([ADA, CY], [AGAIN], ["no"])
    reason = questions[0]["reason"]
    assert sent == []
    assert reason.index(ADA["body"]) < reason.index("This one was cut off too") < reason.index(CY["body"])


@pytest.mark.asyncio
async def test_a_call_that_a_person_changed_says_nothing_of_the_lost_one():
    sent, questions = await _talk([{"to": "ada"}], [{"to": "ada"}, {"to": "ada"}], [{"to": "ben"}, "no"])
    assert sent == [{"to": "ben"}] and len(questions) == 2


@pytest.mark.parametrize(
    ("now", "other_work", "near"),
    [
        ({"to": "ada"}, [], True),
        ({"to": "ADA"}, [], True),
        ({"to": "ada", "body": "Thanks!"}, [{"to": "ada", "body": "Welcome"}], False),
        ({"to": "ben", "body": "x"}, [], False),
        # Short values are names and numbers: near is another one.
        ({"to": "ana"}, [], False),
        ({"to": "ben", "body": "Your drill is due back on Friday, please."}, [], True),
        ({"to": "ben", "body": "Your drill is due back on Friday, please."},
         [{"to": "cy", "body": "Your drill is due back on Friday, please."}], False),
        ({"other": "ada"}, [], False),
        ({"meta": {"ref": "INV-12", "days": [7, 8]}}, [], True),
        ({"meta": {"ref": "INV-13", "days": [9, 8]}}, [{"meta": {"days": [9, 8]}}], False),
        ({}, [], False),
    ],
)
def test_what_may_be_a_second_try(now, other_work, near):
    lost = {"to": "ada", "body": "Your drill is due back on Friday please", "cc": "", "urgent": True,
            "meta": {"ref": "inv 12", "days": [7, 8]}}
    known = closest(likeness(lost, item) for item in other_work)
    assert may_repeat(lost, now, known) is near
    assert not may_repeat(lost, {"cc": "", "urgent": True}, {}), "these say nothing"

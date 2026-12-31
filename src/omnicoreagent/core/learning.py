"""Whether a lesson makes an agent better, found out by practice.

A lesson is words: a skill the agent could read. Whether it helps, does nothing or
makes other answers worse can't be told by reading it. So finished runs are done
again as practice (core/practice.py), with the lesson and without it, and the
developer's own function says which were right. The lesson is worth keeping only
when it did clearly better: by more than luck gives about one time in twenty, and
with nothing now always wrong that was always right.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import itertools
import json
import math
import random
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from omnicoreagent.core.logging import logger
from omnicoreagent.core.own_thread import call_theirs
from omnicoreagent.core.practice import PracticeRun, practise, why_not
from omnicoreagent.core.runs import supports_run_state
from omnicoreagent.core.skills.lessons import LearnedSkill
from omnicoreagent.governance.models import BudgetLimit

# How often luck alone may pass a lesson that does nothing.
LUCK = 0.05
# The time your function has for one run.
MEASURE_SECONDS = 60.0
TIMES_AT_MOST = 5
WORKS_AT_MOST = 60
NO_PRICE = "This model has no known price. Set the budget in model_tokens or model_calls"

# Set while your function judges a run: what it runs itself is no work of the agent's.
_judges: ContextVar[bool] = ContextVar("omnicoreagent_judges", default=False)

Measure = Callable[[PracticeRun], Any]


@dataclass
class Learning:
    """How an agent learns, and what that may cost. Learning is off without it.

    ``measure`` is given each practice run, and says if it was right: True or False,
    a number from 0 to 1, or None when it can't say. It can be async.

    ``budget`` is for testing one lesson and ``budget_per_month`` for all of them:
    lists like a policy's (``{"meter": "model_cost_usd", "limit": 2.0}``). Neither
    ever spends a goal's budget or a user's. When it runs out, the lesson that was
    being tested isn't kept: half a test proves nothing.
    """

    measure: Measure
    budget: list[Any]
    budget_per_month: list[Any] | None = None
    # How many pieces of past work a lesson is tested on, and how often each is done
    # with it and without it.
    works: int = 10
    times: int = 2
    # The longest one practice run may take.
    timeout_seconds: float = 300.0
    # A lesson that the test finds better is used once a person agrees. False uses it
    # at once; it can still be undone, and is watched all the same.
    ask_a_person: bool = True
    # How often the agent looks for something to learn, and how many of its runs have
    # to have gone wrong with the lessons it has now. 0: it only tests what you offer.
    look_every: str | int | timedelta = "1d"
    after_failures: int = 3

    def __post_init__(self) -> None:
        if not callable(self.measure):
            raise ValueError("Learning needs measure: a function that says if a practice run was right")
        self.budget = _limits(self.budget, "budget", "total")
        self.budget_per_month = _limits(self.budget_per_month or [], "budget_per_month", "month")
        if not self.budget:
            raise ValueError("Learning needs a budget: what testing one lesson may cost")
        # The ways to deal the scores grow with it, sixfold for each one more.
        if isinstance(self.times, bool) or not isinstance(self.times, int) or not 1 <= self.times <= TIMES_AT_MOST:
            raise ValueError(f"Learning's times must be a whole number from 1 to {TIMES_AT_MOST}")
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)) or self.timeout_seconds <= 0:
            raise ValueError("Learning's timeout_seconds must be more than 0")
        if isinstance(self.works, bool) or not isinstance(self.works, int) or not clearly_better(
            [((1.0,) * self.times, (0.0,) * self.times)] * max(self.works, 0)
        ):
            raise ValueError(f"{self.works} pieces of work, {self.times} times each, are too few to tell a lesson from luck")
        if self.works > WORKS_AT_MOST:
            raise ValueError(f"Learning's works may be {WORKS_AT_MOST} at most: only the latest runs are remembered")
        if isinstance(self.after_failures, bool) or not isinstance(self.after_failures, int) or self.after_failures < 0:
            raise ValueError("Learning's after_failures must be a whole number, 0 or more")
        _ = self.look_seconds

    @property
    def look_seconds(self) -> int:
        from omnicoreagent.background.goals import seconds_of

        return seconds_of(self.look_every, "look_every")

    @staticmethod
    def practisable(agent: Any) -> bool:
        return supports_run_state(agent.memory_router) if agent.memory_router is not None else True

    def budgets_for(self, agent_name: str, lesson_id: str) -> list[dict[str, Any]]:
        budgets = [{"goal_id": f"lesson:{agent_name}:{lesson_id}", "limits": [asdict(limit) for limit in self.budget]}]
        if self.budget_per_month:
            limits = [asdict(limit) for limit in self.budget_per_month]
            budgets.append({"goal_id": f"learning:{agent_name}", "limits": limits})
        return budgets


def _limits(given: Any, name: str, window: str) -> list[BudgetLimit]:
    if isinstance(given, (dict, BudgetLimit)):
        given = [given]
    if not isinstance(given, (list, tuple)):
        raise ValueError(f'Learning\'s {name} must be a list, such as [{{"meter": "model_cost_usd", "limit": 2.0}}], not {given!r}')
    limits = []
    for item in given or []:
        limit = asdict(item) if isinstance(item, BudgetLimit) else dict(item)
        if limit.get("window", window) != window and not isinstance(item, BudgetLimit):
            raise ValueError(f"{name} counts by {'the month' if window == 'month' else 'the lesson'}: leave out its window")
        limits.append(BudgetLimit(**{**limit, "window": window, "on_exhausted": "terminate"}))
    return limits


@dataclass
class TriedWork:
    """One piece of past work, and how right it was each time."""

    run_id: str
    without: list[float]
    with_it: list[float]


@dataclass
class LessonResult:
    """What came of testing a lesson. ``better`` is the answer, and ``why`` says it
    in words. ``finished`` is False when the test had to stop: then ``better`` says
    nothing about the lesson, and ``again`` whether it may go better later."""

    better: bool
    why: str
    finished: bool = True
    again: bool = False
    works: list[TriedWork] = field(default_factory=list)
    # How right the work was on average, from 0 to 1.
    without: float | None = None
    with_it: float | None = None
    practice_runs: int = 0
    cost_usd: float | None = None
    tokens: int = 0


# --- the arithmetic ------------------------------------------------------------------


def luck_of(works: list[tuple[tuple[float, ...], tuple[float, ...]]]) -> float:
    """How often luck alone gives a difference this large: each piece of work's
    scores, ``(with, without)``, are dealt out again in every possible way."""
    seen, chances = 0, {0: 1.0}
    for with_it, without in works:
        # In hundredths, so the sums meet and there are never many of them.
        scores = [round(score * 100) for score in (*with_it, *without)]
        whole, count = sum(scores), len(with_it)
        seen += 2 * sum(scores[:count]) - whole
        deals = list(itertools.combinations(range(len(scores)), count))
        added: dict[int, float] = {}
        for deal in deals:
            difference = 2 * sum(scores[place] for place in deal) - whole
            added[difference] = added.get(difference, 0.0) + 1 / len(deals)
        spread: dict[int, float] = {}
        for total, chance in chances.items():
            for difference, share in added.items():
                spread[total + difference] = spread.get(total + difference, 0.0) + chance * share
        chances = spread
    return sum(chance for total, chance in chances.items() if total >= seen)


def broke(with_it: Any, without: Any) -> bool:
    """Work that always went right, and now always goes wrong."""
    return min(without) >= 1 and max(with_it) <= 0


def clearly_better(works: list[tuple[tuple[float, ...], tuple[float, ...]]]) -> bool:
    if not works or any(broke(*work) for work in works):
        return False
    return sum(sum(w) for w, _ in works) > sum(sum(o) for _, o in works) and luck_of(works) <= LUCK


def clearly_worse(now: list[float], before: list[float], luck: float = 0.01) -> bool:
    """Whether real runs go worse than they did, by more than luck gives one time in
    a hundred: it is looked at several times, and each look is another chance."""
    if not now or not before or sum(now) / len(now) >= sum(before) / len(before):
        return False
    every, seen = [*now, *before], sum(now)
    if set(every) <= {0.0, 1.0}:
        # Exact: so many right ones, dealt out over all the runs.
        right, n, size = int(sum(every)), len(every), len(now)
        ways = math.comb(n, size)
        low = sum(math.comb(right, k) * math.comb(n - right, size - k) for k in range(int(seen) + 1) if size - k <= n - right)
        return low / ways <= luck
    dealt = random.Random(0)
    as_low = sum(sum(dealt.sample(every, len(now))) <= seen + 1e-9 for _ in range(4000))
    return (as_low + 1) / 4001 <= luck


# --- the test ------------------------------------------------------------------------


class _Stop(Exception):
    """The test can't go on; the message says why. ``again``: later it may."""

    def __init__(self, why: str, *, again: bool = False) -> None:
        super().__init__(why)
        self.again = again


def is_judging() -> bool:
    return _judges.get()


async def score_of(measure: Measure, run: PracticeRun) -> float | None:
    if run.status != "completed":
        # It took too many steps or too long: that is wrong, whoever judges it.
        return 0.0
    token = _judges.set(True)
    try:
        said = await call_theirs(measure, run, seconds=MEASURE_SECONDS, may_hang=5)
    finally:
        _judges.reset(token)
    if said is None:
        return None
    score = float(said)
    if not 0 <= score <= 1:
        raise ValueError(f"measure must say True, False, None or a number from 0 to 1; it said {said!r}")
    return score


def fingerprint(agent: Any, learning: Learning, kept: tuple[LearnedSkill, ...] = ()) -> str:
    """What the runs without a lesson depend on. When it changes, they are done anew."""
    model = {k: v for k, v in dict(agent.model_config or {}).items() if "key" not in k.lower()}
    tools = getattr(agent.local_tools, "tools", None) or {}
    manager = getattr(getattr(agent, "agent", None), "skill_manager", None)
    skills = {}
    for name, skill in (manager.skills if manager is not None else {}).items():
        try:
            skills[name] = (skill.path / "SKILL.md").read_text(encoding="utf-8")
        except OSError:
            skills[name] = skill.description
    try:
        judged_by = inspect.getsource(learning.measure)
    except (OSError, TypeError):
        judged_by = getattr(learning.measure, "__qualname__", type(learning.measure).__qualname__)
    parts = [
        agent.name, getattr(agent, "system_instruction", None), model, agent.agent_config,
        {name: [getattr(t, "description", None), getattr(t, "inputSchema", None)] for name, t in tools.items()},
        [server.get("name") for server in agent.mcp_tools or [] if isinstance(server, dict)], skills,
        sorted(lesson.text for lesson in kept), judged_by, learning.times, learning.works,
    ]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=_plainly).encode()).hexdigest()[:24]


def _plainly(value: Any) -> Any:
    # Never ``repr``: it can hold an address in memory, which each process has anew.
    if isinstance(value, (set, frozenset)):
        return sorted(map(str, value))
    if hasattr(value, "__dict__") and not callable(value):
        return {str(key): item for key, item in vars(value).items() if not key.startswith("_")}
    return getattr(value, "__qualname__", None) or type(value).__qualname__


def cannot_price(agent: Any, learning: Learning) -> bool:
    if not any(limit.meter == "model_cost_usd" for limit in (*learning.budget, *learning.budget_per_month)):
        return False
    estimate = getattr(agent.llm_connection, "estimate_cost", None)
    return not callable(estimate) or estimate(SimpleNamespace(request_tokens=1000, response_tokens=1000, details={})) is None


async def try_lesson(
    agent: Any,
    lesson: LearnedSkill,
    past: list[dict[str, Any]],
    *,
    learning: Learning,
    came_from: list[str] | tuple[str, ...] = (),
    kept: list[LearnedSkill] | tuple[LearnedSkill, ...] = (),
    saved: dict[str, Any] | None = None,
    tools_of: Callable[[dict[str, Any]], Awaitable[list[Any]]] | None = None,
    lesson_id: str | None = None,
    tried: list[TriedWork] | tuple[TriedWork, ...] = (),
    after_each: Callable[[LessonResult], Awaitable[bool]] | None = None,
) -> LessonResult:
    """Test ``lesson`` on ``past``, records of the agent's finished runs, the best to
    try first. ``came_from`` names the runs it was taken from: at most half of the
    work is theirs, or it would mark its own homework. ``kept`` are the lessons the
    agent has already: they are there with and without this one, but for an earlier
    version of it, which this one replaces. ``saved`` keeps how the runs
    without a lesson went, for the next lesson; the caller keeps it. ``tools_of``
    gives the tools a run had besides the agent's own. ``tried`` is what a test that was
    cut off had found, and ``after_each`` is told after each piece of work: the test
    ends when it says False."""
    if not agent._initialized:
        await agent.initialize()
    result = LessonResult(False, "")
    saved = {} if saved is None else saved
    if cannot_price(agent, learning):
        result.finished = False
        result.why = NO_PRICE
        return result
    test = _LessonTest(agent, lesson, tuple(kept), learning, saved, tools_of, lesson_id or lesson.name, result)
    test.after_each = after_each
    result.works = list(tried)
    try:
        await test.run(past, set(came_from))
    except _Stop as stop:
        result.finished, result.better, result.why, result.again = False, False, str(stop), stop.again
    return result


class _LessonTest:
    def __init__(self, agent, lesson, kept, learning, saved, tools_of, lesson_id, result) -> None:
        self.agent, self.learning, self.saved = agent, learning, saved
        self.kept = kept
        self.with_it = (*(other for other in kept if other.name != lesson.name), lesson)
        self.tools_of, self.result = tools_of, result
        self.budgets = learning.budgets_for(agent.name, lesson_id)
        self.version = fingerprint(agent, learning, kept)
        self.last_problem: str | None = None
        self.measure_failed = False

    async def run(self, past: list[dict[str, Any]], came_from: set[str]) -> None:
        result, wanted = self.result, self.learning.works
        usable = [record for record in past if why_not(record) is None]
        its_own = [record for record in usable if record["run_id"] in came_from]
        others = [record for record in usable if record["run_id"] not in came_from]
        have = len(others) + min(len(its_own), wanted // 2)
        if have < wanted:
            raise _Stop(f"There isn't enough past work yet: a test needs {wanted} finished runs, and {have} can be used", again=True)
        # Work it wasn't taken from first, then in turns. Half of the work is others'.
        order = []
        for place in range(len(others)):
            order.append(others[place])
            if place < len(its_own):
                order.append(its_own[place])
        beyond_checking = looked_at = 0
        known = {work.run_id for work in result.works}
        own_used = len(known & came_from)
        for record in order:
            if record["run_id"] in known:
                continue
            own = record["run_id"] in came_from
            if own and own_used >= wanted // 2:
                continue
            if looked_at >= 2 * wanted:
                break
            looked_at += 1
            without = await self._without(record)
            if without is None:
                await self._go_on()
                continue
            with_it = await self._times(record, self.with_it)
            if with_it is None:
                beyond_checking += 1
                if beyond_checking > wanted // 4:
                    raise _Stop(
                        "With the lesson, the agent does too much that past runs have no answer for, so nobody can say if it helps"
                        + self._problem()
                    )
                await self._go_on()
                continue
            own_used += own
            result.works.append(TriedWork(record["run_id"], without, with_it))
            # In a thread: with many pieces the arithmetic takes a second or two.
            if await asyncio.to_thread(self._is_settled, wanted):
                return
            await self._go_on()
        raise _Stop(
            f"Only {len(result.works)} of the {looked_at} past runs that were tried could be judged, and a test needs {wanted}"
            + self._problem()
        )

    async def _go_on(self) -> None:
        # Also after work that couldn't be judged: whoever else could take the test
        # over has to hear that it is going on (2026-12-30).
        if self.after_each is not None and not await self.after_each(self.result):
            raise _Stop("The test was ended")

    def _problem(self) -> str:
        return f". The last one: {self.last_problem}" if self.last_problem else ""

    def _is_settled(self, wanted: int) -> bool:
        result = self.result
        works = [(tuple(work.with_it), tuple(work.without)) for work in result.works]
        scores = [[score for work in works for score in work[side]] for side in (0, 1)]
        result.with_it, result.without = (round(sum(s) / len(s), 3) for s in scores)
        rates = f"{result.with_it:.0%} right with it, {result.without:.0%} without"
        if broke(*works[-1]):
            result.why = f"Work that always went right now always goes wrong ({result.works[-1].run_id})"
            return True
        left = wanted - len(works)
        if left == 0:
            result.better = clearly_better(works)
            result.why = f"Clearly better: {rates}" if result.better else f"Not clearly better: {rates}"
            return True
        times = self.learning.times
        if not clearly_better(works + [((1.0,) * times, (0.0,) * times)] * left):
            # Whatever the rest says. The money is better spent on another lesson.
            result.why = f"Not clearly better: {rates}, and the rest can't change that"
            return True
        return False

    async def _without(self, record: dict[str, Any]) -> list[float] | None:
        key = f"{self.version}:{record['run_id']}"
        if key in self.saved:
            return self.saved[key]
        self.measure_failed = False
        scores = await self._times(record, self.kept)
        if not self.measure_failed:  # That may pass; what can't be judged stays so.
            self.saved[key] = scores
        return scores

    async def _times(self, record: dict[str, Any], lessons: tuple[LearnedSkill, ...]) -> list[float] | None:
        """How right this piece of work was, each time; None when it can't be judged."""
        scores = []
        for _ in range(self.learning.times):
            tools = await self.tools_of(record) if self.tools_of is not None else None
            run = await practise(
                self.agent, record, lessons=lessons, tools=tools, budgets=self.budgets,
                timeout_seconds=self.learning.timeout_seconds,
            )
            result = self.result
            result.practice_runs += 1
            result.tokens += int(run.usage.get("total_tokens") or 0)
            if run.cost_usd is not None:
                result.cost_usd = round((result.cost_usd or 0.0) + run.cost_usd, 10)
            if run.termination_reason == "budget_exhausted":
                raise _Stop("The budget ran out before the test was over")
            if run.status == "failed" and run.termination_reason == "provider_error":
                raise _Stop("The model failed, so the test couldn't be finished", again=True)
            if run.status == "completed" and not run.counts:
                self.last_problem = f"{run.off_the_record} of its {len(run.calls)} tool calls had no saved answer ({run.run_id})"
                return None
            try:
                score = await score_of(self.learning.measure, run)
            except Exception as exc:  # noqa: BLE001 - the developer's own function
                logger.warning(f"measure failed on practice of {run.run_id}: {type(exc).__name__}: {exc}")
                self.measure_failed = True
                # Its words stay in the log: they can hold what somebody wrote.
                self.last_problem = f"measure failed with {type(exc).__name__}"
                return None
            if score is None:
                self.last_problem = f"measure couldn't say if it was right ({run.run_id})"
                return None
            scores.append(score)
        return scores

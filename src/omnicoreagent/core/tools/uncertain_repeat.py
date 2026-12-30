"""A call that may repeat one whose outcome was lost.

A process died right after a payment. On resume the model was told the outcome
was unknown, and asked to pay again: with no approval rule on the tool, it paid
twice in 10 of 10 runs (2026-12-27). The runtime knew the first call might have
gone through, and let the second one run.

``governance_config["uncertain_repeat"]`` says what happens to such a repeat:

- ``ask`` (the default): a person is asked.
- ``ask_always``: a person is asked about every other call of that tool as well,
  until somebody or a check has settled the lost one. No guess about words.
- ``skip``: the repeat is not run and nobody is asked, as if a person had said no.
  That is the lost call, and the first other call of its tool in the run.
- ``off``: it runs, as any other call.

An answer is about the arguments that were asked for. After a no, a call with
those is refused. Other work that comes later runs without a second question,
and a call that may be a second try at the lost one in other words is asked
about again (``core/likeness.py``). Only an answer about the lost call's own
arguments settles it: a yes to Ben's email used to settle Ada's, which was then
sent twice with no question (two reviews, 2026-12-29).

A tool can answer for itself: ``register_tool(check=...)`` is asked first, and
when it knows whether the lost call took effect, nobody else is asked.

A run that is part of a task or a goal can be handed the calls an earlier run
lost (``record["carried"]``). They count like its own: an agent sent an email,
its process died, and the next wake-up sent it again (20 of 20 on 0.8.2,
2026-12-29), because each run knew only its own calls.

Only a lost outcome counts: the process died, or the call was cut off (its time
limit, a cancel, a connection that dropped). A tool that returned or raised an
error answered, and what to do next stays with the model.
"""

from __future__ import annotations

from datetime import datetime
from functools import partial
import inspect
from typing import Any

from omnicoreagent.core.likeness import closest, likeness, may_repeat
from omnicoreagent.core.logging import logger
from omnicoreagent.core.own_thread import call_theirs
from omnicoreagent.core.runs import (
    ANSWERS,
    BY_CHECK,
    answers_on,
    arguments_digest,
    arguments_of,
    current_run,
    cut_off_with_its_program,
    exact_arguments,
    is_known_done,
    nearest_first,
    others_too,
    settled,
    shown_arguments,
    side_effects,
)
from omnicoreagent.governance.errors import ApprovalRequiredError, PolicyDeniedError
from omnicoreagent.governance.models import PolicyEffect

MODES = ("ask", "ask_always", "skip", "off")

# The runtime's own tools. The agent's files and saved results change nothing
# outside it; a program's calls are each checked on their own; and an agent
# that works in a shell has to be able to run its tests again after a crash
# (the policy's own rules on commands still hold).
RUNTIME_TOOLS = frozenset({"workspace", "artifact", "discovery", "code", "sandbox", "goal"})

_LOST = frozenset({"unknown", "cancelled", "timeout"})

# How long a tool's check may take before it counts as "cannot tell".
CHECK_SECONDS = 30.0
# Lost calls one run is handed, the newest first. A list this long means that
# nothing has asked for those tools again for a long time.
CARRY_AT_MOST = 100
# On a lost call that is passed on: how close other work came to it.
OTHER_WORK = "other_work"


class RepeatRefused(PolicyDeniedError):
    """A repeat of a lost call that is not run, and that nobody is asked about."""

    code = "uncertain_repeat"


def repeat_scope(provider: str | None, arguments: Any) -> str | None:
    """Which work a call belongs to when its tool runs other things: a skill's
    script. None for a tool that is the work itself."""
    if provider != "skill" or not isinstance(arguments, dict):
        return None
    return arguments_digest({key: arguments.get(key) for key in ("skill_name", "script_name")})


async def authorize_repeat(engine: Any, single_tool: Any, requests: list) -> bool:
    """Decide a call that may repeat a lost one, and authorize it.

    False when it repeats nothing uncertain: the policy alone decides it.
    Otherwise it returns only once the call may run, and raises when it waits
    for a person or is refused.
    """
    mode = getattr(engine, "uncertain_repeat", "off")
    run = current_run()
    if mode == "off" or not requests or run is None or not getattr(run, "enabled", False):
        return False
    lost, now = await _lost_calls_repeated_by(run, single_tool.tool_call_id)
    if not lost:
        return False
    effects = {engine.evaluator.evaluate(engine.policy, request).effect for request in requests}
    near = []
    if PolicyEffect.DENY not in effects:
        near = await _ask_the_check(single_tool, run, lost, now)
    if effects != {PolicyEffect.ALLOW}:
        # The policy comes first: what it denies stays denied, and what it asks
        # about is asked every time, with a warning about the lost call. The
        # answer about the lost call's own arguments settles that one here too.
        requests[0].metadata["repeat_of"] = [
            call["tool_call_id"] for call in lost
            if call.get("arguments_digest") == now.get("arguments_digest")
            and not settled(call, _answers_about(run.record, call))
        ]
        return False
    # One at a time: two repeats in one turn are one question, not two.
    async with run.repeat_lock:
        await _decide(engine, single_tool, requests, run, lost, now, mode, near)
    return True


async def _decide(engine, single_tool, requests, run, lost, now, mode, near) -> None:
    name, digest = single_tool.tool_name, now.get("arguments_digest")
    nobody = mode == "skip" or engine.approval_resolver is None
    unanswered = []
    for call in lost:
        answers = _answers_about(run.record, call)
        if any(answer["by"] == now["tool_call_id"] for answer in answers):
            # This is the call they were asked about: the approval holds the answer.
            unanswered.append(call)
            continue
        waiting = next((a for a in answers if a["decision"] == "pending"), None)
        if waiting is not None:
            await run.wait_with(waiting["approval_id"], now["tool_call_id"])
            raise ApprovalRequiredError(
                f"It waits with another {name} call of this turn, which a person was asked about."
            )
        answer = next((a for a in answers if a["digest"] == digest), None)
        if answer is None:
            if not answers or _is_open_to(run.record, call, answers, now, asks=not nobody, near=near, every=mode == "ask_always"):
                unanswered.append(call)
        elif answer["decision"] == "deny":
            if is_known_done([answer]):
                raise _already_done(name)
            raise RepeatRefused(
                f"Not run: this {name} call was already refused "
                f"{'in an earlier run' if answer.get('earlier_run') else 'in this run'}"
                ", because an earlier "
                "one may have taken effect. Do not ask for it again with the same arguments. "
                "Carry on without it, and say that its outcome is unknown.",
                metadata={"reason_code": "uncertain_repeat"},
            )
        elif _asked_together(_call(run.record, answer["by"]) or {}, now):
            raise RepeatRefused(
                f"Not run: a person approved one repeat of this {name} call, and this turn asked "
                "for it twice.",
                metadata={"reason_code": "uncertain_repeat"},
            )
    if not unanswered:
        await engine.authorize_all(requests)
        return
    ids = [call["tool_call_id"] for call in unanswered]
    if nobody:
        # The first other call of the tool is refused for the rest of the run
        # as well: it may be the lost one in other words. Whatever comes after
        # it runs, since a guess about words would drop real work with nobody
        # there to see it.
        await run.note_repeat_answer(
            ids, decision="deny", by=now["tool_call_id"], digest=digest, alone=True
        )
        raise RepeatRefused(
            f"Not run: {_what_was_lost(name, unanswered, now, run.record)} "
            + ("This agent does not repeat such a call. " if mode == "skip" else "Nobody can be asked. ")
            + "Check what happened if you can; otherwise carry on and say that its outcome is "
            "unknown, and that this call was not made. Do not ask for it again with the same arguments.",
            metadata={"reason_code": "uncertain_repeat"},
        )
    requests[0].metadata.update(
        uncertain_repeat=_what_was_lost(name, unanswered, now, run.record),
        repeat_of=ids,
        developer_hint=_hint(single_tool),
    )
    try:
        await engine.authorize_all(requests)
    except ApprovalRequiredError as exc:
        if exc.metadata.get("resolved_by"):
            await run.note_repeat_answer(ids, decision="deny", by=now["tool_call_id"], digest=digest)
            raise ApprovalRequiredError(
                f"{exc}. The earlier {name} call may have taken effect, so do not ask for this one "
                "again with the same arguments. Carry on without it.",
                metadata=exc.metadata,
            ) from exc
        raise
    await run.note_repeat_answer(
        ids, decision="approve", by=now["tool_call_id"], digest=_digest_that_ran(run.record, now)
    )


def _is_open_to(record: dict, call: dict, answers: list[dict], now: dict, *, asks: bool, near: list[dict], every: bool = False) -> bool:
    """Whether a lost call that was answered about before is open again to this
    one, which nobody has answered. ``asks``: there is somebody to ask.
    ``near``: the calls that a check found done, and can't tell from this one.
    ``every``: until somebody has answered about the lost call itself, ask about
    every call, not only one that looks like it."""
    if call in near:
        # With nobody to ask, the first such call is refused, as after any loss.
        return asks or not any(a.get("alone") for a in answers)
    own = call.get("arguments_digest")
    if any(a["by"] == BY_CHECK or (a["digest"] == own and a["decision"] == "approve") for a in answers):
        return False  # known, or repeated with somebody's yes
    if now.get("arguments_digest") == own:
        return not settled(call, answers)
    about_it = is_known_done(answers) or any(a["digest"] == own for a in answers)
    return asks and (every and not about_it or _may_repeat(record, call, now))


def _may_repeat(record: dict, call: dict, now: dict) -> bool:
    """Whether ``now`` may be a second try at a lost call, in other words."""
    lost, asked = arguments_of(record, call), arguments_of(record, now)
    return may_repeat(lost, asked, _other_work(record, call, lost))


def _other_work(record: dict, call: dict, lost: dict[str, Any] | None) -> dict[str, float]:
    """How close the calls that are known to be other work come to a lost one.
    Only those made since: a welcome mail to Ada, sent before her reminder was
    lost, says nothing of a second reminder."""
    calls = record.get("tool_calls") or []
    since = next((n for n, item in enumerate(calls) if item is call), -1)
    let_through = {a["by"] for a in _answers_about(record, call) if a["decision"] == "approve"}
    known = [
        item for item in calls[since + 1:]
        if (item.get("outcome") == "success" or item.get("tool_call_id") in let_through)
        and item.get("arguments_digest") != call.get("arguments_digest")
        and _same_tool(item, call)
    ]
    return closest(
        [call.get(OTHER_WORK) or {}, *(likeness(lost, arguments_of(record, item)) for item in known)]
    )


def _digest_that_ran(record: dict, now: dict) -> str | None:
    """A person can approve a call with other arguments than were asked for. The
    answer is about those: Ada changed to Ben says nothing of Ada."""
    for approval in reversed(record.get("approvals") or []):
        if approval.get("tool_call_id") == now["tool_call_id"] and approval.get("edited_arguments"):
            return arguments_digest(approval["edited_arguments"])
    return now.get("arguments_digest")


def _already_done(name: str) -> RepeatRefused:
    return RepeatRefused(
        f"Not run: this {name} call was already done. It was cut off before its result was "
        "saved, and it is confirmed that it took effect. Carry on as after a success.",
        metadata={"reason_code": "already_done"},
    )


async def _ask_the_check(single_tool: Any, run: Any, lost: list[dict], now: dict) -> list[dict]:
    """Settle what the tool's own check can, before anyone is asked.

    Raises when the call being made is the one that already happened. Returns
    the calls that did happen, and that it can't tell from this one.
    """
    near: list[dict] = []
    if getattr(_registered(single_tool), "check", None) is None:
        return near
    async with run.repeat_lock:
        asked = {a.get("tool_call_id") for a in run.record.get("approvals") or []}
        if now["tool_call_id"] in asked:
            return near  # a person has this one
        for call in lost:
            answers = _answers_about(run.record, call)
            if any(a["by"] == BY_CHECK and a["decision"] == "deny" for a in answers):
                if await _was_that_one(single_tool, run.record, call, now):
                    near.append(call)
                continue
            if settled(call, answers):
                continue
            happened = await settled_by_check(single_tool, call, run.record)
            if happened is None:
                continue
            await run.note_repeat_answer(
                [call["tool_call_id"]],
                decision="deny" if happened else "approve",
                by=BY_CHECK,
                digest=call.get("arguments_digest") if happened else None,
            )
            if happened and await _was_that_one(single_tool, run.record, call, now):
                near.append(call)
    return near


async def _was_that_one(single_tool: Any, record: dict, call: dict, now: dict) -> bool:
    """Whether a call may ask, in other words, for what a check has found done.
    With a check that said yes, "Could you review our docs?" went to Ada a
    second time (the third review, 2026-12-29). The check is asked about this
    call too: an invitation is known by its email, whatever else it says.
    Raises when it is that one; true when the check can't say."""
    if call.get("arguments_digest") == now.get("arguments_digest"):
        raise _already_done(now["tool_name"])
    if not _may_repeat(record, call, now):
        return False
    done = await settled_by_check(single_tool, now, record)
    if done:
        raise _already_done(now["tool_name"])
    return done is None


def _registered(single_tool: Any) -> Any:
    registry = getattr(getattr(single_tool.tool_executor, "tool_handler", None), "local_tools", None)
    get_tool = getattr(registry, "get_tool", None)
    return get_tool(single_tool.tool_name) if callable(get_tool) else None


async def settled_by_check(
    single_tool: Any, call: dict[str, Any], record: dict[str, Any]
) -> bool | None:
    """Whether a lost call took effect, by its tool's check. None: nobody can say."""
    tool = _registered(single_tool)
    arguments = call.get("arguments") if call.get("from_run") else exact_arguments(record, call)
    if arguments is None:
        # Kept redacted, or made by a program: the check would be asked about a
        # different call, and a "no" would let the real one run twice.
        return None
    try:
        return await run_check(tool, arguments)
    except Exception as exc:  # noqa: BLE001 - a check that fails cannot tell.
        logger.warning(
            f"The check of {tool.name} failed ({type(exc).__name__}: {exc}); "
            "the lost call counts as unknown"
        )
        return None


async def run_check(tool: Any, arguments: dict[str, Any]) -> bool | None:
    """Ask a tool's check about one call, with the arguments that call had."""
    called = inspect.signature(tool.function).bind(**arguments)
    called.apply_defaults()
    given = dict(called.arguments)
    parameters = inspect.signature(tool.check).parameters.values()
    if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters):
        given = {p.name: given[p.name] for p in parameters if p.name in given}
    answer = await call_theirs(partial(tool.check, **given), seconds=CHECK_SECONDS, key=id(tool.check), may_hang=10)
    if answer is None or isinstance(answer, bool):
        return answer
    raise TypeError(f"a check returns True, False or None, not {type(answer).__name__}")


async def unsettled_calls(
    record: dict[str, Any], store: Any, *, keep_refusals: bool = False
) -> list[dict[str, Any]]:
    """What a run that is over leaves to the next run of the same work: its lost
    calls that nobody settled, and the ones it was handed and did not settle.

    ``keep_refusals`` also passes on the ones answered with a no, with that
    answer. One goal is one piece of work, so "don't invite Ada again" holds
    for all of it; a nightly job's next night is new work.
    """
    left = []
    for call in record.get("carried") or []:
        kept = _to_pass_on(record, call, keep_refusals)
        if kept is not None:
            near = _other_work(record, call, call.get("arguments"))
            left.append({**{k: v for k, v in call.items() if k != ANSWERS}, OTHER_WORK: near, **kept})
    calls = record.get("tool_calls") or []
    for call in calls:
        if (
            call.get("idempotent")
            or call.get("provider") in RUNTIME_TOOLS
            # The run is over, so a call that still reads "started" was cut off.
            or not (call.get("outcome") in _LOST or call.get("state") == "started")
        ):
            continue
        kept = _to_pass_on(record, call, keep_refusals)
        if kept is None:
            continue
        if _is_delegation(call) and not await _workers_may_have_acted(
            store, record, call["tool_call_id"]
        ):
            continue
        left.append(
            {
                **{
                    key: call.get(key)
                    for key in (
                        "tool_name", "provider", "server", "repeat_scope",
                        "arguments_digest", "started_at",
                    )
                },
                # A model may use the same call ID in every run.
                "tool_call_id": f"{record['run_id']}/{call['tool_call_id']}",
                "from_run": record["run_id"],
                "arguments": exact_arguments(record, call),
                OTHER_WORK: _other_work(record, call, exact_arguments(record, call)),
                **kept,
            }
        )
    if len(left) > CARRY_AT_MOST:
        logger.warning(
            f"Run {record['run_id']} leaves {len(left)} calls with an unknown outcome; "
            f"the next run is handed the newest {CARRY_AT_MOST}"
        )
    return left[-CARRY_AT_MOST:]


def _to_pass_on(record: dict, call: dict, keep_refusals: bool) -> dict[str, Any] | None:
    """What the next run is told of the answers about a lost call, or None when
    the call is settled and needs no passing on."""
    # A question the run ended on was not answered: ask again.
    answers = [a for a in _answers_about(record, call) if a["decision"] != "pending"]
    refused = [a for a in answers if a["decision"] == "deny"]
    if settled(call, answers) and not (keep_refusals and refused):
        return None
    if not answers:
        return {}
    if not keep_refusals:
        # Somebody was asked about other work, and that is over. What may be the
        # lost call is asked about from here on.
        answers = [{"decision": "approve", "by": answers[0]["by"], "digest": None}]
    own = call.get("arguments_digest")
    return {
        ANSWERS: [
            {
                "decision": answer["decision"],
                "by": answer["by"] if answer["by"] == BY_CHECK or answer.get("earlier_run")
                else f"{record['run_id']}/{answer['by']}",
                # Refused with nobody there, other work is held for one run only.
                "digest": answer["digest"] if answer["digest"] == own or not answer.get("alone") else None,
                "earlier_run": True,
                **({"happened": True} if answer.get("happened") else {}),
            }
            for answer in answers
        ]
    }


def _call(record: dict[str, Any], tool_call_id: str | None) -> dict[str, Any] | None:
    return next((c for c in record.get("tool_calls") or [] if c["tool_call_id"] == tool_call_id), None)


async def _lost_calls_repeated_by(run: Any, tool_call_id: str) -> tuple[list[dict], dict]:
    """The earlier calls of this run, and those handed to it, whose outcome was
    lost and which the call being made now may repeat, and that call's own entry."""
    calls = run.record.get("tool_calls") or []
    by_id = {call["tool_call_id"]: call for call in calls}
    now = by_id.get(tool_call_id)
    if now is None or now.get("idempotent") or now.get("provider") in RUNTIME_TOOLS:
        return [], now or {}
    found = []
    for call in calls:
        if (
            call is now
            or call.get("idempotent")
            or not _same_tool(call, now)
            or not (call.get("outcome") in _LOST or cut_off_with_its_program(call, by_id))
            # The second of two calls of one turn was asked for before the
            # first was lost, so it is not a repeat of it.
            or _asked_together(call, now)
        ):
            continue
        if _is_delegation(now) and not await _workers_may_have_acted(
            run.store, run.record, call["tool_call_id"]
        ):
            continue
        found.append(call)
    for call in run.record.get("carried") or []:
        if _same_tool(call, now):
            found.append(call)
    return found, now


def _same_tool(one: dict[str, Any], two: dict[str, Any]) -> bool:
    return all(
        one.get(key) == two.get(key) for key in ("tool_name", "provider", "server", "repeat_scope")
    )


def _answers_about(record: dict[str, Any], call: dict[str, Any]) -> list[dict[str, Any]]:
    """What was answered about a lost call, the latest first: by the approvals
    that asked about it, or on the call itself when it was decided on the spot."""
    answers = []
    for approval in reversed(record.get("approvals") or []):
        if approval.get("delegated_run_id") or call["tool_call_id"] not in (
            approval.get("repeat_of") or []
        ):
            continue
        decision = approval.get("decision")
        if decision not in {"approve", "deny"}:
            # Nobody decided in time: that is a no.
            expires = approval.get("expires_at")
            now = datetime.now(datetime.fromisoformat(expires).tzinfo) if expires else None
            expired = approval.get("status") == "expired" or (
                now is not None and now > datetime.fromisoformat(expires)
            )
            decision = "deny" if expired else "pending"
        answers.append(
            {
                "decision": decision,
                "by": approval.get("tool_call_id"),
                "digest": arguments_digest(approval["edited_arguments"])
                if approval.get("edited_arguments") else approval.get("arguments_digest"),
                "approval_id": approval["approval_id"],
            }
        )
    return [*answers, *reversed(answers_on(call))]


def _what_was_lost(
    name: str, lost: list[dict[str, Any]], now: dict[str, Any], record: dict[str, Any]
) -> str:
    digest = now.get("arguments_digest")
    call, *rest = nearest_first(record, lost, now)
    if call.get("arguments_digest") == digest:
        which = "the same arguments"
    else:
        which = f"different arguments{shown_arguments(record, call)}"
    started = str(call.get("started_at") or "")[:16].replace("T", " ")
    answers = _answers_about(record, call)
    said_no = any(
        a["decision"] == "deny" and a["by"] != BY_CHECK and not a.get("alone")
        and a["digest"] == call.get("arguments_digest")
        for a in answers
    )
    known = is_known_done(answers)
    return (
        f"An earlier {name} call with {which}"
        f"{f' (started {started} UTC)' if started else ''} was cut off before its result was "
        f"saved, {'and it did take effect' if known else 'so it may already have taken effect'}."
        f"{' Somebody already said no to doing it again.' if said_no and not known else ''}{others_too(record, rest)}"
    )


def _hint(single_tool: Any) -> str:
    how = (
        "have its MCP server set idempotentHint or readOnlyHint"
        if single_tool.tool_provider == "mcp"
        else "register it with idempotent=True, or with a check= that says whether a lost call happened,"
    )
    return (
        f"If {single_tool.tool_name} is safe to repeat, {how} and it is not asked about. "
        'governance_config["uncertain_repeat"] changes this for the whole agent: "skip" or "off".'
    )


def _asked_together(call: dict[str, Any], now: dict[str, Any]) -> bool:
    return (
        call.get("step") == now.get("step")
        and not call.get("parent_tool_call_id")
        and not now.get("parent_tool_call_id")
    )


def _is_delegation(call: dict[str, Any]) -> bool:
    return call.get("provider") == "subagent" or call.get("tool_name") == "spawn_subagents"


async def _workers_may_have_acted(store: Any, record: dict[str, Any], tool_call_id: str) -> bool:
    """Whether a worker this lost delegation started may have changed something
    outside the agent. A worker whose record can't be read may have."""
    noted = [d for d in record.get("delegations") or [] if d.get("tool_call_id") == tool_call_id]
    if not noted:
        return True
    for delegation in noted:
        try:
            child = await store.get_run_state(delegation["child_run_id"])
        except Exception:  # noqa: BLE001 - unreadable: it may have acted.
            child = None
        if child is None:
            return True
        for effect in side_effects(child):
            call = _call(child, effect["tool_call_id"]) or {}
            if call.get("provider") in RUNTIME_TOOLS - {"sandbox"}:
                continue
            if _is_delegation(call) and not await _workers_may_have_acted(
                store, child, call["tool_call_id"]
            ):
                continue
            return True
    return False

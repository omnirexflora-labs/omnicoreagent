"""A call that may repeat one whose outcome was lost.

A process died right after a payment. On resume the model was told the outcome
was unknown, and asked to pay again: with no approval rule on the tool, it paid
twice in 10 of 10 runs (2026-12-27). The runtime knew the first call might have
gone through, and let the second one run.

``governance_config["uncertain_repeat"]`` says what happens to such a repeat:

- ``ask`` (the default): a person is asked, once for each lost call.
- ``skip``: the repeat is not run and nobody is asked, as if a person had said no.
- ``off``: it runs, as any other call.

Whatever the answer, it settles the lost call: later calls to the tool are not
asked about because of it. After a no, the same call is refused, and one with
other arguments runs.

Only a lost outcome counts: the process died, or the call was cut off (its time
limit, a cancel, a connection that dropped). A tool that returned or raised an
error answered, and what to do next stays with the model.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from omnicoreagent.core.runs import (
    arguments_digest,
    current_run,
    cut_off_with_its_program,
    side_effects,
)
from omnicoreagent.governance.errors import ApprovalRequiredError, PolicyDeniedError
from omnicoreagent.governance.models import PolicyEffect

MODES = ("ask", "skip", "off")

# The runtime's own tools. The agent's files and saved results change nothing
# outside it; a program's calls are each checked on their own; and an agent
# that works in a shell has to be able to run its tests again after a crash
# (the policy's own rules on commands still hold).
_NEVER_ASKED = frozenset({"workspace", "artifact", "discovery", "code", "sandbox"})

_LOST = frozenset({"unknown", "cancelled", "timeout"})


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
    if effects != {PolicyEffect.ALLOW}:
        # The policy comes first: what it denies stays denied, and what it asks
        # about is asked every time, with a warning about the lost call.
        return False
    # One at a time: two repeats in one turn are one question, not two.
    async with run.repeat_lock:
        await _decide(engine, single_tool, requests, run, lost, now, mode)
    return True


async def _decide(engine, single_tool, requests, run, lost, now, mode) -> None:
    name, digest = single_tool.tool_name, now.get("arguments_digest")
    unanswered = []
    for call in lost:
        answer = _answer_for(run.record, call)
        if answer is None or answer["by"] == now["tool_call_id"]:
            # Nobody was asked yet, or this is the call they were asked about:
            # the approval holds the answer.
            unanswered.append(call)
        elif answer["decision"] == "pending":
            await run.wait_with(answer["approval_id"], now["tool_call_id"])
            raise ApprovalRequiredError(
                f"It waits with another {name} call of this turn, which a person was asked about."
            )
        elif answer["decision"] == "deny" and digest in {call.get("arguments_digest"), answer["digest"]}:
            raise RepeatRefused(
                f"Not run: this {name} call was already refused in this run, because an earlier "
                "one may have taken effect. Do not ask for it again with the same arguments. "
                "Carry on without it, and say that its outcome is unknown.",
                metadata={"reason_code": "uncertain_repeat"},
            )
        elif (
            answer["decision"] == "approve"
            and digest == answer["digest"]
            and _asked_together(_call(run.record, answer["by"]) or {}, now)
        ):
            raise RepeatRefused(
                f"Not run: a person approved one repeat of this {name} call, and this turn asked "
                "for it twice.",
                metadata={"reason_code": "uncertain_repeat"},
            )
    if not unanswered:
        await engine.authorize_all(requests)
        return
    ids = [call["tool_call_id"] for call in unanswered]
    if mode == "skip" or engine.approval_resolver is None:
        await run.note_repeat_answer(ids, decision="deny", by=now["tool_call_id"], digest=digest)
        raise RepeatRefused(
            f"Not run: {_what_was_lost(name, unanswered, now)} "
            + ("This agent does not repeat such a call. " if mode == "skip" else "Nobody can be asked. ")
            + "Check what happened if you can; otherwise carry on and say that its outcome is "
            "unknown. If this call is for different work, ask for it again.",
            metadata={"reason_code": "uncertain_repeat"},
        )
    requests[0].metadata.update(
        uncertain_repeat=_what_was_lost(name, unanswered, now),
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
    await run.note_repeat_answer(ids, decision="approve", by=now["tool_call_id"], digest=digest)


def _call(record: dict[str, Any], tool_call_id: str | None) -> dict[str, Any] | None:
    return next((c for c in record.get("tool_calls") or [] if c["tool_call_id"] == tool_call_id), None)


async def _lost_calls_repeated_by(run: Any, tool_call_id: str) -> tuple[list[dict], dict]:
    """The earlier calls of this run whose outcome was lost and which the call
    being made now may repeat, and that call's own entry."""
    calls = run.record.get("tool_calls") or []
    by_id = {call["tool_call_id"]: call for call in calls}
    now = by_id.get(tool_call_id)
    if now is None or now.get("idempotent") or now.get("provider") in _NEVER_ASKED:
        return [], now or {}
    found = []
    for call in calls:
        if (
            call is now
            or call.get("idempotent")
            or any(
                call.get(key) != now.get(key)
                for key in ("tool_name", "provider", "server", "repeat_scope")
            )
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
    return found, now


def _answer_for(record: dict[str, Any], call: dict[str, Any]) -> dict[str, Any] | None:
    """What was answered about a lost call: by the approval that asked about
    it, or on the call itself when it was decided on the spot."""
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
        return {
            "decision": decision,
            "by": approval.get("tool_call_id"),
            "digest": approval.get("arguments_digest"),
            "approval_id": approval["approval_id"],
        }
    return call.get("repeat_answer")


def _what_was_lost(name: str, lost: list[dict[str, Any]], now: dict[str, Any]) -> str:
    call = lost[-1]
    same = call.get("arguments_digest") == now.get("arguments_digest")
    started = str(call.get("started_at") or "")[:16].replace("T", " ")
    return (
        f"An earlier {name} call with {'the same' if same else 'different'} arguments"
        f"{f' (started {started} UTC)' if started else ''} was cut off before its result was "
        "saved, so it may already have taken effect."
    )


def _hint(single_tool: Any) -> str:
    how = (
        "have its MCP server set idempotentHint or readOnlyHint"
        if single_tool.tool_provider == "mcp"
        else "register it with idempotent=True"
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
            if call.get("provider") in _NEVER_ASKED - {"sandbox"}:
                continue
            if _is_delegation(call) and not await _workers_may_have_acted(
                store, child, call["tool_call_id"]
            ):
                continue
            return True
    return False

"""Execute a complete native tool turn and persist correlated feedback."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from omnicoreagent.core.credentials import scrub_credentials
from omnicoreagent.core.agents.loop_detection import ToolInteraction
from omnicoreagent.core.budgets import BudgetExhaustedForRun, RunAwaitingBudget
from omnicoreagent.core.model_protocol import ModelTurn
from omnicoreagent.core.runs import RunSuspended, current_run, waiting_for_approval
from omnicoreagent.governance.calls import current_tool_call
from omnicoreagent.core.tools.call_start import call_began, may_have_acted
from omnicoreagent.core.tools.uncertain_repeat import repeat_scope
from omnicoreagent.core.tools.local_tool_handler import LocalToolHandler
from omnicoreagent.governance.calls import tool_call_metadata
from omnicoreagent.governance.errors import GovernanceError, PolicyDeniedError
from omnicoreagent.core.tools.mcp_tool_handler import MCPToolHandler
from omnicoreagent.core.tools.tool_executor import ToolExecutor
from omnicoreagent.core.types import AgentState, ToolCallResult
from omnicoreagent.core.token_usage import Usage
from omnicoreagent.core.telemetry import ActorType, SpanStatus, TelemetryActor
from omnicoreagent.core.telemetry.recorder import redacts_governed_arguments


@dataclass
class ToolFeedback:
    message: dict
    metadata: dict
    interaction: ToolInteraction
    observation_event_id: str | None = None


class CallbackHandler:
    def __init__(self, callback):
        self.callback = callback

    async def call(self, tool_name, tool_args):
        return await self.callback(tool_args)


async def execute_native_turn(
    agent,
    *,
    turn: ModelTurn,
    catalog,
    local_tools,
    sessions,
    session_state,
    session_id,
    add_message_to_history,
    run_usage,
    telemetry_recorder=None,
    model_call_span_id: str | None = None,
    model_call_event_id: str | None = None,
    model_response_event_id: str | None = None,
    agent_step_span_id: str | None = None,
    resuming: bool = False,
    unknown_outcome_ids: set[str] | None = None,
):
    """Run one model turn's tool calls.

    ``resuming`` runs calls of an assistant turn that is already in the
    history (a run continuing after approval or a crash): the turn is not
    stored again. ``unknown_outcome_ids`` are calls a stopped process had
    started and that are not safe to repeat: they are not run, and the model
    is told their outcome is unknown.
    """
    # Decode once. Freeze resolution against the schemas supplied for this turn;
    # discovery cannot unlock a sibling in the same batch.
    decoded_arguments = {}
    resolutions = {}
    rejection_reasons: dict[str, str] = {}
    for request in turn.tool_calls:
        try:
            arguments = request.decode_arguments()
        except ValueError as exc:
            resolutions[request.id] = exc
            rejection_reasons[request.id] = "invalid_arguments"
            continue
        decoded_arguments[request.id] = arguments
        try:
            resolutions[request.id] = catalog.resolve(request, arguments=arguments)
        except ValueError as exc:
            resolutions[request.id] = exc
            rejection_reasons[request.id] = (
                "unknown_tool"
                if request.name.lower() not in catalog.visible
                else "arguments_rejected"
            )
    # Event IDs of each call's request/resolution records, so the execution
    # records can point back to them.
    call_links: dict[str, dict[str, str | None]] = {}

    assistant = turn.assistant_message()
    # History keeps the real arguments so the model sees its own past calls in
    # later runs; governance redacts them in telemetry, not here.
    stored_calls = deepcopy(assistant["tool_calls"])
    metadata = {
        "agent_name": agent.agent_name,
        "interaction_version": 2,
        "has_tool_calls": True,
        "tool_calls": stored_calls,
        "model_message": {**assistant, "tool_calls": stored_calls},
    }
    if not resuming:
        await add_message_to_history(
            role="assistant", content=turn.text, metadata=metadata, session_id=session_id
        )
        session_state.messages.append(assistant)
    session_state.state = AgentState.TOOL_CALLING
    # Calls governance asked a person to decide: their results are not stored
    # (the call has not happened), and the run pauses after this step.
    awaiting: set[str] = set()
    awaiting_budget: list[dict] = []

    async def dispatch(call_id, binding, arguments, *, outcome, started, parent=None):
        """Run one resolved call on the governed path: the handler for its
        provider, the write-ahead run record, then the governed runner. Model
        calls and calls from a program (``parent`` is the run_code call) both
        go through here."""
        if binding.provider == "subagent":

            async def delegate(params):
                if agent.governance_engine is not None:
                    from omnicoreagent.governance.capabilities import (
                        subagent_spawn_authority_requests,
                    )

                    # A governed agent must not reach tools through a
                    # child that nothing governs.
                    if not _is_governed(binding.agent):
                        raise PolicyDeniedError(
                            f"Delegation refused: agent '{binding.agent.name}' is not "
                            "governed. A governed agent can only delegate to agents "
                            "with governance enabled."
                        )

                    child_tools = getattr(binding.agent, "local_tools", None)
                    requests = subagent_spawn_authority_requests(
                        subagent_specs=[
                            {"name": binding.agent.name, "task": params.get("query", "")}
                        ],
                        tool_names=[
                            tool["name"] for tool in child_tools.get_available_tools()
                        ]
                        if child_tools
                        else [],
                        mcp_servers=list(getattr(binding.agent, "mcp_tools", {}) or {}),
                        memory_scope=session_id,
                    )
                    # An ask names this call, so the run pauses on it and a
                    # resume runs it (without it the ask was an orphan and
                    # the delegation just failed).
                    for request in requests:
                        request.metadata = {**tool_call_metadata(), **(request.metadata or {})}
                    await agent.governance_engine.authorize_all(requests)
                from omnicoreagent.core.subagents import park_child, parked_child

                lead_run = current_run()
                parked = parked_child(lead_run, binding.agent.name)
                name, result = await agent.subagent_runner.run(
                    {"agent": binding.agent.name, "parameters": params},
                    [binding.agent],
                    session_id,
                    telemetry_recorder=telemetry_recorder,
                    redact_parameters=redacts_governed_arguments(
                        telemetry_recorder, agent.governance_engine is not None
                    ),
                    resume_run_id=parked,
                )
                if isinstance(result, BaseException):
                    raise result
                if isinstance(result, dict) and result.get("status") in {
                    "awaiting_approval", "awaiting_budget"
                }:
                    # The child is waiting for a person: the lead waits with
                    # it (the rc7 gate, B7-1). Its record is read where the
                    # child keeps it.
                    await park_child(
                        lead_run,
                        call=current_tool_call(),
                        name=binding.agent.name,
                        child_run_id=result.get("run_id"),
                        result=result,
                        memory_router=getattr(binding.agent, "memory_router", None),
                    )
                if isinstance(result, dict) and isinstance(
                    result.get("metric"), Usage
                ):
                    run_usage.incr(result["metric"])
                return {
                    "status": result.get("status", "success")
                    if isinstance(result, dict)
                    else "success",
                    "data": result,
                }

            handler = CallbackHandler(delegate)
        elif binding.provider == "discovery":

            async def discover(params):
                return {
                    "status": "success",
                    "data": catalog.discover(params["query"]),
                }

            handler = CallbackHandler(discover)
        elif binding.provider == "mcp":
            handler = MCPToolHandler(
                sessions or {},
                binding.server,
                guardrail=agent.guardrail,
                telemetry_recorder=telemetry_recorder,
                tool_call_id=call_id,
                idempotent=bool(getattr(binding, "idempotent", False)),
            )
        elif binding.provider == "code":

            async def program(params):
                return await _run_code(call_id, params)

            handler = CallbackHandler(program)
        else:
            handler = LocalToolHandler(local_tools)
        resolved = ToolCallResult(
            ToolExecutor(handler),
            binding.name,
            arguments,
            call_id,
            binding.provider if binding.provider != "subagent" else "local",
            binding.server,
        )
        # Recorded as started before it runs (write-ahead): if the run
        # stops now, its record shows this call may have had an effect.
        # If the record cannot be saved, the call does not run.
        run = current_run()
        if run is not None and run.before_a_call is not None:
            try:
                await run.before_a_call(bool(getattr(binding, "idempotent", False)))
            except Exception:
                run.tool_never_began(
                    tool_call_id=call_id,
                    tool_name=binding.name,
                    provider=binding.provider,
                    parent_tool_call_id=parent,
                    idempotent=bool(getattr(binding, "idempotent", False)),
                )
                raise
        if run is not None:
            await run.tool_started(
                tool_call_id=call_id,
                tool_name=binding.name,
                provider=binding.provider,
                arguments=arguments,
                parent_tool_call_id=parent,
                idempotent=bool(getattr(binding, "idempotent", False)),
                server=binding.server,
                repeat_scope=repeat_scope(binding.provider, arguments),
            )
            started["flag"] = True
        # The runner holds the deadline, starting it once the call is
        # recorded, and records why it stopped the call, so the tool record
        # reports a timeout distinctly from a cancelled run.
        result = await agent.governed_tool_runner.execute(
            single_tool=resolved,
            telemetry_recorder=telemetry_recorder,
            result_guardrail=agent.guardrail,
            telemetry_links={
                "batch_id": batch_id,
                "model_call_event_id": model_call_event_id,
                "model_response_event_id": model_response_event_id,
                **call_links.get(call_id, {}),
                "tool_provider": binding.provider,
                **({"parent_tool_call_id": parent} if parent else {}),
            },
            telemetry_outcome=outcome,
            deadline_seconds=(
                # A worker is bounded by its own limits and the run's deadline,
                # not by the time allowed for one tool call.
                getattr(agent, "subagent_timeout", None)
                if binding.name == "spawn_subagents"
                else agent.tool_call_timeout
            ),
        )
        return result, resolved

    async def _run_code(parent_id, params):
        """Run a program in Monty; its tool calls are dispatched like model calls.

        A call that needs approval pauses the whole program: it is stored,
        signed, on the run's record and continues from that call on resume.
        """
        import base64

        from omnicoreagent.core.model_protocol import ToolRequest
        from omnicoreagent.core.tools.code_mode import (
            ProgramPaused,
            _PauseHere,
            callable_name,
            run_program,
            sign_snapshot,
            verify_snapshot,
        )

        config = agent.code_mode
        run = current_run()
        stored = ((run.record.get("code_programs") if run else None) or {}).get(parent_id)
        resume_from = None
        first_number = 1
        if stored:
            blob = base64.b64decode(stored["snapshot"])
            if not verify_snapshot(blob, stored.get("signature"), config):
                return {
                    "status": "error",
                    "message": (
                        "The stored program could not be verified and was not resumed "
                        "(it was changed, or a different snapshot key is configured)."
                    ),
                }
            resume_from = blob
            first_number = int(stored["paused_call_number"])
        numbers = iter(range(first_number, 1_000_000))

        def tool_function(binding):
            async def call(kwargs, args):
                number = next(numbers)
                if args:
                    names = list((binding.parameters or {}).get("properties") or {})
                    kwargs = {**dict(zip(names, args)), **kwargs}
                call_id = f"{parent_id}.{number}"
                resolved_binding, arguments = catalog.resolve(
                    ToolRequest(call_id, binding.exposed_name, json.dumps(kwargs, default=str)),
                    arguments=kwargs,
                )
                started = {"flag": False}
                outcome: dict = {}
                try:
                    result, _ = await dispatch(
                        call_id,
                        resolved_binding,
                        arguments,
                        outcome=outcome,
                        started=started,
                        parent=parent_id,
                    )
                except asyncio.TimeoutError:
                    # Recorded as a plain error, the call read as one that had
                    # answered, and its repeat was never questioned.
                    result = {
                        "status": "error",
                        "error_type": "timeout",
                        "message": (
                            f"{binding.name} timed out; it may still take effect. "
                            "Check before calling it again."
                        ),
                    }
                except Exception as exc:
                    result = {"status": "error", "message": str(exc)}
                    if isinstance(exc, GovernanceError):
                        result["governance_error_code"] = exc.code
                if _waiting_for_approval(call_id):
                    # A person has to decide this call: pause the program here.
                    run = current_run()
                    # A program's call is not in the conversation, so the
                    # approver would not see what it asks for: keep its
                    # arguments on the approval (the run's own record only;
                    # the trace keeps them under the capture policy).
                    for approval in list(run.record.get("approvals", [])):
                        if (
                            approval.get("status") == "pending"
                            and approval.get("tool_call_id") == call_id
                            and approval.get("arguments") is None
                        ):
                            await run.update_approval(approval["approval_id"], arguments=arguments)
                    await run.tool_finished(
                        tool_call_id=call_id, outcome=None, state="awaiting_approval"
                    )
                    raise _PauseHere(call_id, number)
                if started["flag"]:
                    await _record_tool_outcome(
                        call_id, result, acted=may_have_acted(outcome.get("call_start"))
                    )
                if result.get("status", "success") == "success":
                    return result.get("data")
                raise RuntimeError(result.get("message") or f"{binding.name} failed")

            return call

        functions = {
            binding.name: tool_function(binding)
            for binding in catalog.bindings.values()
            if binding.provider not in {"code", "subagent", "discovery"}
            and config.allows(binding.name)
            and callable_name(binding.name)
        }
        try:
            result = await run_program(
                params.get("code", ""),
                functions=functions,
                config=config,
                resume_from=resume_from,
            )
        except ProgramPaused as paused:
            if run is not None:
                await run.save_code_program(
                    parent_id,
                    {
                        "snapshot": base64.b64encode(paused.snapshot).decode(),
                        "signature": sign_snapshot(paused.snapshot, config),
                        "paused_call_id": paused.call_id,
                        "paused_call_number": paused.call_number,
                        "output": paused.output,
                    },
                )
            return {
                "status": "error",
                "message": f"The program is waiting for approval of {paused.call_id}.",
                "data": {"output": paused.output},
            }
        if run is not None and stored:
            await run.save_code_program(parent_id, None)  # finished: drop it
        return result

    async def one(request):
        resolved = None
        outcome: dict = {}
        signature_args = deepcopy(decoded_arguments.get(request.id, request.arguments))
        run_call_started = False
        try:
            resolution = resolutions[request.id]
            if isinstance(resolution, ValueError):
                raise resolution
            binding, arguments = resolution
            if request.id in (unknown_outcome_ids or set()):
                raise _UnknownOutcome()
            call_started = {"flag": False}
            try:
                result, resolved = await dispatch(
                    request.id, binding, arguments, outcome=outcome, started=call_started
                )
            finally:
                run_call_started = call_started["flag"]
        except (BudgetExhaustedForRun, RunAwaitingBudget) as stop:
            # A call the run cannot afford is not a failed call: the run ends
            # or waits for a person, and nothing is recorded against the tool.
            # Handed back, not raised: raised, it cancelled the turn's other
            # calls and dropped the results of those that ran (the 0.5.0rc5
            # gate). The batch raises it once they have all finished.
            if run_call_started and getattr(stop, "before_the_call", False):
                # Refused before the tool ran: not an unknown outcome. It runs
                # on resume once a person tops the budget up.
                await current_run().tool_finished(
                    tool_call_id=request.id, outcome=None, state="not_run"
                )
            return _BudgetStop(stop)
        except _UnknownOutcome:
            run = current_run()
            finished = next(
                (
                    call
                    for call in (run.record["tool_calls"] if run is not None else [])
                    if call["tool_call_id"] == request.id
                    and call["state"] == "completed"
                    and call["outcome"] in {"success", "error", "denied", "rejected"}
                ),
                None,
            )
            if finished is not None:
                # The trace of this segment says how the call really ended,
                # not "cancelled" for want of an execution record (the
                # 0.5.0rc2 gate).
                outcome["recovered_outcome"] = finished["outcome"]
            if finished is not None and finished["outcome"] in {"denied", "rejected"}:
                message = (
                    f"This call was refused ({finished['outcome']}) and did not run; "
                    "the reason was lost when the process running it stopped."
                )
            elif finished is not None and finished["outcome"] == "error":
                # It ended with an error before the process stopped, so its
                # details were lost (reported on PR #340): do not claim it
                # took effect, because an error may have happened before or
                # after a partial side effect.
                message = (
                    "This call ended with an error, and its details were lost "
                    "when the process running it stopped. Whether it took effect "
                    "is unknown: check before calling it again."
                )
            elif finished is not None:
                # It ran to the end and reported success; only its result was
                # lost with the process. Its recorded outcome stands, and it is
                # not run again.
                message = (
                    f"This call finished (it reported {finished['outcome']}), but its "
                    "result was lost when the process running it stopped. It has "
                    "taken effect: do not call it again without checking."
                )
            else:
                message = (
                    "This call was interrupted before it finished (the process "
                    "running it stopped), so its outcome is unknown: it may or "
                    "may not have taken effect. Check before calling it again."
                )
            children = [
                call
                for call in (run.record["tool_calls"] if run is not None else [])
                if call.get("parent_tool_call_id") == request.id
            ]
            if children:
                # A run_code program records each inner tool call in the WAL
                # under parent_tool_call_id. Surface those factual states (no
                # arguments) so the model knows which inner calls finished and
                # which got cut off, and close any dangling started children.
                child_notes = []
                for child in children:
                    c_name = child.get("tool_name") or "unknown_tool"
                    c_state = child.get("state")
                    c_outcome = child.get("outcome")
                    if c_state == "completed":
                        child_notes.append(f"{c_name} (completed: {c_outcome})")
                    elif c_state == "awaiting_approval":
                        child_notes.append(f"{c_name} (awaiting_approval)")
                    else:
                        child_notes.append(f"{c_name} (interrupted before finishing)")
                message += (
                    " Before stopping, calls recorded inside it were: "
                    + ", ".join(child_notes)
                    + "."
                )
            result = {
                "tool_name": request.name,
                # As every tool result: a governed agent's never carries
                # argument values (the model keeps its own call); an
                # ungoverned one's does (the 0.5.0rc2 and rc3 gates).
                "args": {} if agent.governance_engine is not None else arguments,
                "status": "error",
                "data": None,
                "message": message,
                "error_type": "unknown_outcome",
            }
            if run is not None:
                if finished is None:
                    await run.tool_finished(tool_call_id=request.id, outcome="unknown")
                for child in children:
                    if child.get("state") == "started":
                        await run.tool_finished(
                            tool_call_id=child["tool_call_id"], outcome="unknown"
                        )
        except asyncio.CancelledError:
            result = {
                "tool_name": request.name,
                "args": {},
                "status": "error",
                "data": None,
                # It may have taken effect before it stopped (the 0.5.0rc5
                # gate): said so, as for a call whose process stopped.
                "message": (
                    "Tool execution was cancelled; it may already have taken effect. "
                    "Check before calling it again."
                ),
                "error_type": "cancelled",
            }
        except asyncio.TimeoutError:
            if call_began(outcome.get("call_start")) and not getattr(binding, "idempotent", False):
                # Its function was running in a thread when the limit fired,
                # and a thread cannot be stopped: the effect can still land.
                # That is an unknown outcome, the same as for a call a crash
                # cut off, not a timeout (the support desk chaos run,
                # 2026-10-07: a customer was told a refund was not issued).
                # A call that never began, or that is safe to repeat, keeps
                # the plain timeout.
                result = {
                    "tool_name": request.name,
                    "args": {},
                    "status": "error",
                    "data": None,
                    "message": (
                        "This call ran past its time limit and its outcome is "
                        "unknown: it had already started and cannot be stopped, "
                        "so it may still take effect, or may already have. It did "
                        "not necessarily fail. Check what it did before calling "
                        "it again, and before telling the user it failed."
                    ),
                    "error_type": "unknown_outcome",
                }
            else:
                result = {
                    "tool_name": request.name,
                    "args": {},
                    "status": "error",
                    "data": None,
                    # A tool running in a thread cannot be stopped: it may still
                    # finish and take effect after this (the 0.5.0rc5 gate: a card
                    # "failed due to a timeout" was charged).
                    "message": (
                        "Tool execution timed out; it may still take effect, as a "
                        "running call cannot always be stopped. Check before calling it again."
                    ),
                    "error_type": "timeout",
                }
        except Exception as exc:
            result = {
                "tool_name": request.name,
                "args": {},
                "status": "error",
                "data": None,
                "message": str(exc),
            }
            if isinstance(exc, GovernanceError):
                # Authority the tool asked for while it ran (a sandbox
                # command) was refused: a denial, as for the call's own.
                result["governance_error_code"] = exc.code
        # Whatever the tool printed, a credential the runtime holds is not
        # handed to the model, the run's state, the workspace or the trace.
        result = scrub_credentials(result)
        if run_call_started:
            if _waiting_for_approval(request.id):
                awaiting.add(request.id)
                await current_run().tool_finished(
                    tool_call_id=request.id, outcome=None, state="awaiting_approval"
                )
            elif (mirrored := _waiting_for_budget(request.id)) is not None:
                # A worker of this call ran out of budget: the lead waits
                # with it, and this call runs again when the lead resumes.
                await current_run().tool_finished(
                    tool_call_id=request.id, outcome=None, state="awaiting_budget"
                )
                await current_run().note_continuation(request.id)
                awaiting_budget.append(mirrored)
            else:
                await _record_tool_outcome(
                    request.id, result, acted=may_have_acted(outcome.get("call_start"))
                )
        # Loop signatures use normalized, guarded contents before artifact IDs
        # and governed-history redaction can change their representation.
        signature_result = {
            key: value for key, value in result.items() if key != "args"
        }
        binding = catalog.bindings.get(request.name.lower())
        if request.name.lower() not in catalog.visible:
            binding = None
        if isinstance(signature_result.get("governance"), dict):
            signature_result["governance"] = {
                key: value
                for key, value in signature_result["governance"].items()
                if key not in {"request_id", "decision_id"}
            }
        if (
            binding
            and binding.provider == "subagent"
            and isinstance(signature_result.get("data"), dict)
        ):
            # Child-run accounting/trace IDs change even when its answer does not.
            # Do not strip similarly named fields from ordinary business payloads.
            signature_result["data"] = {
                key: value
                for key, value in signature_result["data"].items()
                if key not in {"metric", "run_id", "trace_id", "session_id"}
            }
        interaction = ToolInteraction(
            provider=binding.provider if binding else "unavailable",
            server=binding.server if binding else None,
            name=binding.name if binding else request.name.lower(),
            arguments=signature_args,
            result={
                key: value
                for key, value in signature_result.items()
                if key != "tool_name"
            },
        )
        original_data = result.get("data")
        result = agent.tool_result_offloader.maybe_offload_result(
            result,
            session_id,
            tool_call_result=resolved,
        )
        if telemetry_recorder is not None and result.get("data") != original_data:
                await telemetry_recorder.emit_event(
                    "workspace_offload",
                    actor=TelemetryActor(type=ActorType.WORKSPACE),
                output={
                    "tool_call_id": request.id,
                    "tool_name": result["tool_name"],
                        "reference": result.get("data"),
                    },
                    metadata={
                        "batch_id": batch_id,
                        "tool_call_id": request.id,
                        "model_call_event_id": model_call_event_id,
                        "model_response_event_id": model_response_event_id,
                        "phase": "tool_result_offload",
                    },
                )
        content = json.dumps(result, ensure_ascii=False, default=str)
        observation_event_id = None
        if telemetry_recorder is not None:
            observation_event = await telemetry_recorder.emit_event(
                "tool_observation",
                actor=TelemetryActor(type=ActorType.MODEL),
                output={
                    "tool_call_id": request.id,
                    "tool_name": result["tool_name"],
                    "message": {
                        "role": "tool",
                        "tool_call_id": request.id,
                        "content": content,
                    },
                },
                metadata={
                    "batch_id": batch_id,
                    "tool_call_id": request.id,
                    "model_call_event_id": model_call_event_id,
                    "model_response_event_id": model_response_event_id,
                    "observation_for": request.id,
                    # What this observation was built from; a rejected call
                    # has no execution record, only its request.
                    "tool_requested_event_id": call_links.get(request.id, {}).get(
                        "tool_requested_event_id"
                    ),
                    "tool_span_id": outcome.get("tool_span_id"),
                    "tool_result_event_id": outcome.get("tool_result_event_id"),
                    "recovered_outcome": outcome.get("recovered_outcome"),
                },
            )
            observation_event_id = observation_event.event_id
            session_state.observation_event_ids[request.id] = observation_event_id
        return ToolFeedback(
            message={"role": "tool", "content": content, "tool_call_id": request.id},
            metadata={
                "agent_name": agent.agent_name,
                "interaction_version": 2,
                "tool_call_id": request.id,
                "tool": result["tool_name"],
                "args": result.get("args", {}),
                "observation_event_id": observation_event_id,
            },
            interaction=interaction,
            observation_event_id=observation_event_id,
        )

    batch_span = None
    batch_id = None
    if telemetry_recorder is not None:
        redact_arguments = redacts_governed_arguments(
            telemetry_recorder, agent.governance_engine is not None
        )
        batch_args = []
        for request in turn.tool_calls:
            arguments = decoded_arguments.get(request.id)
            batch_args.append(
                {"invalid_arguments": True}
                if arguments is None
                else {key: "[REDACTED]" for key in arguments}
                if redact_arguments
                else arguments
            )
        payload = {"tool_count": len(turn.tool_calls), "tool_batch_args": batch_args}
        batch_span = await telemetry_recorder.start_span(
            name="tool.batch",
            kind="tool.batch",
            actor=TelemetryActor(type=ActorType.TOOL),
            input=payload,
        )
        batch_id = batch_span.span_id
        batch_metadata = {
            "batch_id": batch_id,
            "agent_step_span_id": agent_step_span_id,
            "model_call_span_id": model_call_span_id,
            "model_call_event_id": model_call_event_id,
            "model_response_event_id": model_response_event_id,
            "tool_call_ids": [request.id for request in turn.tool_calls],
        }
        await telemetry_recorder.emit_event(
            "tool_batch_start",
            input=payload,
            metadata=batch_metadata,
        )
        for request in turn.tool_calls:
            arguments = decoded_arguments.get(request.id)
            requested_input = {
                "tool_call_id": request.id,
                "tool_name": request.name,
                "arguments": (
                    {key: "[REDACTED]" for key in arguments}
                    if arguments is not None and redact_arguments
                    else arguments
                ),
                # The exact argument text the model produced, including text
                # that is not valid JSON; redacted whole under governance.
                "raw_arguments": (
                    "[REDACTED]" if redact_arguments else request.arguments
                ),
            }
            resolution = resolutions[request.id]
            rejection_reason = rejection_reasons.get(request.id)
            resolution_output: dict = {
                "status": "resolved" if isinstance(resolution, tuple) else "rejected",
            }
            if rejection_reason is not None:
                resolution_output["rejection_reason"] = rejection_reason
            if isinstance(resolution, tuple):
                binding, _ = resolution
                resolution_output.update(
                    {
                        "provider": binding.provider,
                        "server": binding.server,
                        "resolved_name": binding.name,
                    }
                )
            else:
                resolution_output.update(
                    {
                        "error_type": resolution.__class__.__name__,
                        "error": str(resolution),
                    }
                )
            relationship_metadata = {
                **batch_metadata,
                "tool_call_id": request.id,
                "rejection_reason": rejection_reason,
            }
            requested_event = await telemetry_recorder.emit_event(
                "tool_requested",
                actor=TelemetryActor(type=ActorType.MODEL),
                input=requested_input,
                output=resolution_output,
                metadata=relationship_metadata,
            )
            links = {"tool_requested_event_id": requested_event.event_id}
            if isinstance(resolution, tuple):
                resolved_event = await telemetry_recorder.emit_event(
                    "tool_resolved",
                    actor=TelemetryActor(type=ActorType.SYSTEM),
                    input=requested_input,
                    output=resolution_output,
                    metadata={
                        **relationship_metadata,
                        "tool_requested_event_id": requested_event.event_id,
                    },
                )
                links["tool_resolved_event_id"] = resolved_event.event_id
            call_links[request.id] = links

    persisted_ids = set()

    async def persist_one(feedback):
        message = feedback.message
        await add_message_to_history(
            role="tool",
            content=message["content"],
            session_id=session_id,
            metadata=feedback.metadata,
        )
        session_state.messages.append(message)
        persisted_ids.add(message["tool_call_id"])

    async def persist_results(results):
        for result in results:
            if result.message["tool_call_id"] in persisted_ids:
                continue
            if result.message["tool_call_id"] in awaiting or result.message["tool_call_id"] in {
                r.get("for") for r in awaiting_budget
            }:
                # A waiting call has no result yet: saved, it would count as
                # answered and never run again on resume.
                continue
            write = asyncio.create_task(persist_one(result))
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                # Finish the in-flight write before reconciling this batch, so
                # cancellation between rows cannot append a completed row twice.
                await write
                raise

    tasks = [asyncio.create_task(one(request)) for request in turn.tool_calls]
    try:
        results = await asyncio.gather(*tasks)
        stops = [r for r in results if isinstance(r, _BudgetStop)]
        if stops:
            # The calls that ran keep their results; the refused ones never
            # started and run once a person tops the budget up.
            await persist_results([r for r in results if isinstance(r, ToolFeedback)])
            # The request that carries every refusal's shortfall: they add up.
            raise max(
                (r.stop for r in stops),
                key=lambda stop: (getattr(stop, "request", None) or {}).get("shortfall") or 0,
            )
        session_state.loop_detector.record_round(
            [result.interaction for result in results]
        )
        await persist_results(results)
        session_state.state = AgentState.OBSERVING
        if telemetry_recorder is not None:
            observation_ids = [
                result.observation_event_id
                for result in results
                if result.observation_event_id
            ]
            await telemetry_recorder.emit_event(
                "observation_pipeline_end",
                output={
                    "tool_count": len(results),
                    "observation_event_ids": observation_ids,
                },
                metadata={
                    "batch_id": batch_id,
                    "model_call_event_id": model_call_event_id,
                    "model_response_event_id": model_response_event_id,
                },
            )
            await telemetry_recorder.emit_event(
                "tool_batch_end",
                output={"tool_count": len(results)},
                metadata={
                    "batch_id": batch_id,
                    "model_call_event_id": model_call_event_id,
                    "model_response_event_id": model_response_event_id,
                },
            )
            await telemetry_recorder.end_span(batch_span.span_id, status=SpanStatus.OK)
    except BaseException as exc:
        for task in tasks:
            if not task.done():
                task.cancel()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        if isinstance(exc, asyncio.CancelledError):
            await persist_results(
                [result for result in outcomes if isinstance(result, ToolFeedback)]
            )
        if telemetry_recorder is not None and batch_span is not None:
            await telemetry_recorder.end_span(
                batch_span.span_id,
                status=SpanStatus.CANCELLED
                if isinstance(exc, asyncio.CancelledError)
                else SpanStatus.ERROR,
                error={"type": type(exc).__name__, "message": str(exc)},
            )
        raise
    if awaiting_budget:
        raise RunAwaitingBudget(awaiting_budget[0])
    if awaiting:
        run = current_run()
        raise RunSuspended(
            [
                approval
                for approval in run.record.get("approvals", [])
                if approval["status"] == "pending"
                and _belongs_to(approval.get("tool_call_id"), awaiting)
            ]
        )


class _BudgetStop:
    """A call of a parallel turn that the budget refused."""

    def __init__(self, stop: BaseException) -> None:
        self.stop = stop


class _UnknownOutcome(Exception):
    """A recovered call that must not run again (not idempotent)."""


def _belongs_to(tool_call_id: str | None, call_ids: set[str]) -> bool:
    """A call, or a call a program made inside one of them."""
    call_id = str(tool_call_id or "")
    return call_id in call_ids or any(call_id.startswith(f"{owner}.") for owner in call_ids)


_waiting_for_approval = waiting_for_approval


def _waiting_for_budget(tool_call_id: str) -> dict | None:
    """A worker's pending budget request mirrored onto this call, if any."""
    run = current_run()
    if run is None:
        return None
    return next(
        (
            request
            for request in run.record.get("budget_requests", [])
            if request.get("status") == "pending"
            and request.get("delegated")
            and request.get("for") == tool_call_id
        ),
        None,
    )


def _is_governed(child: Any) -> bool:
    """Whether a child agent has, or will have, a governance engine."""
    inner = getattr(child, "agent", None)
    if getattr(inner, "governance_engine", None) is not None:
        return True
    config = (getattr(child, "agent_config", None) or {}).get("governance_config") or {}
    return bool(config.get("enabled"))


async def _record_tool_outcome(tool_call_id: str, result: dict, *, acted: bool = False) -> None:
    """Mark a call finished; a cancelled or timed-out call's effect is unknown,
    and so is that of one that failed after its tool began (``acted``)."""
    run = current_run()
    if run is None:
        return
    error_type = result.get("error_type")
    if error_type in {"cancelled", "timeout"}:
        await run.tool_finished(tool_call_id=tool_call_id, outcome=error_type, state="interrupted")
        return
    if error_type == "unknown_outcome":
        # A call that began and ran past its time limit (the chaos run of
        # 2026-10-07): the word the crash rules use, kept as interrupted.
        await run.tool_finished(tool_call_id=tool_call_id, outcome="unknown", state="interrupted")
        return
    if result.get("status", "success") == "success":
        outcome = "success"
    elif result.get("governance_error_code") == "invalid_arguments":
        outcome = "rejected"
    elif result.get("governance_error_code"):
        # Refused by the policy or a person: the trace says `denied`, and the
        # run record says the same (the 0.5.0rc2 gate found them disagreeing).
        outcome = "denied"
    else:
        outcome = "error"
    await run.tool_finished(
        tool_call_id=tool_call_id,
        outcome=outcome,
        may_have_acted=acted and outcome == "error",
    )

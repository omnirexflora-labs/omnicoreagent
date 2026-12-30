import asyncio
from omnicoreagent.core.budgets import BudgetExhaustedForRun, RunAwaitingBudget
from typing import Any

from omnicoreagent.core.budgets import current_budgets
from omnicoreagent.core.practice import current_practice
from omnicoreagent.core.runs import waiting_for_approval
from omnicoreagent.core.runtime.deadline import stop_after
from omnicoreagent.core.telemetry import ActorType, SpanStatus, TelemetryActor
from omnicoreagent.core.telemetry.recorder import redacts_governed_arguments
from omnicoreagent.core.types import (
    ToolCallResult,
)
from omnicoreagent.core.tools.call_start import call_began, note_may_have_acted, tracking_call_start
from omnicoreagent.core.tools.tool_observation_guardrail import scrub_tool_results
from omnicoreagent.core.tools.uncertain_repeat import RepeatRefused, authorize_repeat
from omnicoreagent.governance.calls import on_behalf_of
from omnicoreagent.governance.capabilities import tool_authority_requests
from omnicoreagent.governance.errors import (
    ApprovalRequiredError,
    GovernanceError,
    PolicyDeniedError,
    ToolArgumentsInvalid,
)


def _scrubbed(result: dict[str, Any], guardrail: Any) -> dict[str, Any]:
    succeeded = result.get("status", "success") == "success"
    result = scrub_tool_results([result], guardrail)[0]
    if succeeded and result.get("status") == "error":
        # Only the output was refused: the tool did its work.
        note_may_have_acted()
    return result


class GovernedToolRunner:
    """Authorize and execute one resolved call with telemetry."""

    def __init__(
        self,
        agent_name: str,
        governance_engine: Any = None,
    ):
        self.agent_name = agent_name
        self.governance_engine = governance_engine

    async def execute(
        self,
        *,
        telemetry_outcome: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Authorize and execute one call (see ``_execute``).

        The call's start box is opened here, and put in ``telemetry_outcome``
        as ``call_start``, so the caller can tell after a timeout whether the
        function had begun (a thread cannot be stopped; the chaos run of
        2026-10-07).
        """
        practice = current_practice()
        if practice is not None:
            # Nothing is asked, charged or done: the answer is the saved one.
            single_tool = kwargs["single_tool"]
            return practice.answer(single_tool.tool_name, single_tool.tool_args)
        outcome = telemetry_outcome if telemetry_outcome is not None else {}
        with tracking_call_start(outcome.setdefault("call_start", {})):
            return await self._execute(telemetry_outcome=outcome, **kwargs)

    async def _execute(
        self,
        *,
        single_tool: ToolCallResult,
        telemetry_recorder: Any = None,
        result_guardrail: Any = None,
        telemetry_links: dict[str, Any] | None = None,
        telemetry_outcome: dict[str, Any] | None = None,
        deadline_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Authorize and execute one call.

        ``telemetry_links`` connects the call's records to the model turn and
        tool resolution that produced it; a ``tool_provider`` entry overrides
        the provider reported in telemetry (subagent calls execute through the
        local handler). ``telemetry_outcome`` receives the tool span ID and the
        ID of the event that recorded the call's outcome (result, error, or
        timeout), so the observation built from it can point back to them.
        """
        outcome = telemetry_outcome if telemetry_outcome is not None else {}
        if telemetry_recorder is None:
            async with stop_after(deadline_seconds):
                governance_error = await self._authorize_single_tool(single_tool)
                if governance_error is not None:
                    return self._governance_error_result(
                        single_tool=single_tool,
                        governance_error=governance_error,
                    )
                # Charged once the call is allowed to run, not before: a call
                # that asked and waited was charged at the ask and again when
                # it ran after approval (0.5.1, A3).
                budgets = current_budgets()
                if budgets is not None and budgets.enabled:
                    await _charge_once_allowed(budgets, single_tool)
                # Authority the tool asks for while it runs (a sandbox's
                # network, each command in it) is recorded against this call.
                with on_behalf_of(single_tool.tool_call_id, single_tool.tool_name, single_tool.tool_provider):
                    result = await single_tool.tool_executor.execute(
                        tool_args=single_tool.tool_args,
                        tool_name=single_tool.tool_name,
                    )
                if result_guardrail is not None:
                    result = _scrubbed(result, result_guardrail)
                result.pop("_guardrail_telemetry", None)
                if self.governance_engine is not None:
                    return _redact_tool_result_args(result)
                return result

        links = dict(telemetry_links or {})
        reported_provider = links.pop("tool_provider", None) or single_tool.tool_provider
        telemetry_shape = _tool_telemetry_shape(single_tool)
        telemetry_input = {
            "tool_name": single_tool.tool_name,
            "tool_call_id": single_tool.tool_call_id,
            "tool_provider": reported_provider,
            "tool_server": single_tool.tool_server,
            # Under governance argument values are redacted, not omitted, so
            # the record still shows which arguments the call used.
            "tool_args": (
                {key: "[REDACTED]" for key in single_tool.tool_args}
                if redacts_governed_arguments(
                    telemetry_recorder, self.governance_engine is not None
                )
                and isinstance(single_tool.tool_args, dict)
                else single_tool.tool_args
            ),
        }
        span = await telemetry_recorder.start_span(
            name=single_tool.tool_name,
            kind=telemetry_shape["span_kind"],
            actor=telemetry_shape["actor"],
            input=telemetry_input,
        )
        outcome["tool_span_id"] = span.span_id
        relationship_metadata = {
            **links,
            "tool_call_id": single_tool.tool_call_id,
            "tool_span_id": span.span_id,
            "tool_name": single_tool.tool_name,
            "tool_provider": reported_provider,
            "tool_server": single_tool.tool_server,
        }
        # The deadline covers the call, not the recording of it: it starts
        # once the span is open, so a call stopped by its deadline is always
        # recorded as a timeout rather than left unfinished.
        async with stop_after(deadline_seconds) as own_limit:
            try:
                governance_error = await self._authorize_single_tool(single_tool)
                if governance_error is not None:
                    result = self._governance_error_result(
                        single_tool=single_tool,
                        governance_error=governance_error,
                    )
                    # An ask waits for a person when one was recorded for
                    # this call; with approval_mode "fail" nobody is asked,
                    # and it is a refusal. Arguments that could not be read
                    # were rejected, not refused by a rule.
                    waiting = isinstance(
                        governance_error, ApprovalRequiredError
                    ) and waiting_for_approval(single_tool.tool_call_id)
                    unreadable = isinstance(governance_error, ToolArgumentsInvalid)
                    denied_event = await telemetry_recorder.emit_event(
                        telemetry_shape["error_event"],
                        actor=telemetry_shape["actor"],
                        input=telemetry_input if telemetry_shape["single_event"] else None,
                        output=result,
                        error={
                            "type": governance_error.__class__.__name__,
                            "message": str(governance_error),
                        },
                        metadata={
                            **relationship_metadata,
                            "phase": "approval"
                            if waiting
                            else "rejected"
                            if unreadable
                            else "authorization",
                        },
                    )
                    outcome["tool_result_event_id"] = denied_event.event_id
                    await telemetry_recorder.end_span(
                        span.span_id,
                        status=SpanStatus.SKIPPED if waiting else SpanStatus.ERROR,
                        output=result,
                        error={
                            "type": governance_error.__class__.__name__,
                            "message": str(governance_error),
                        },
                    )
                    return result
                # A call that the run cannot afford is not made. Charged here,
                # once the call is allowed to run: a call that asked and
                # waited was charged at the ask and again when it ran after
                # approval (0.5.1, A3).
                budgets = current_budgets()
                if budgets is not None and budgets.enabled:
                    await _charge_once_allowed(budgets, single_tool)
                if not telemetry_shape["single_event"]:
                    await telemetry_recorder.emit_event(
                        telemetry_shape["call_event"],
                        actor=telemetry_shape["actor"],
                        input=telemetry_input,
                        metadata={**relationship_metadata, "phase": "execution"},
                    )
                # Authority the tool asks for while it runs (a sandbox's
                # network, each command in it) is recorded against this call.
                with on_behalf_of(single_tool.tool_call_id, single_tool.tool_name, single_tool.tool_provider):
                    result = await single_tool.tool_executor.execute(
                        tool_args=single_tool.tool_args,
                        tool_name=single_tool.tool_name,
                    )
                if result_guardrail is not None:
                    result = _scrubbed(result, result_guardrail)
                guardrail_signal = result.pop("_guardrail_telemetry", None)
                if guardrail_signal is not None:
                    await telemetry_recorder.emit_event(
                        "guardrail_violation"
                        if guardrail_signal.get("action") == "blocked"
                        else "guardrail_check",
                        actor=TelemetryActor(type=ActorType.GUARDRAIL),
                        input={
                            "target": "tool_output",
                            "tool_name": single_tool.tool_name,
                            "tool_call_id": single_tool.tool_call_id,
                            "tool_provider": single_tool.tool_provider,
                            "tool_server": single_tool.tool_server,
                        },
                        output=guardrail_signal,
                        metadata={**relationship_metadata, "phase": "output_guardrail"},
                    )
                # The same rule as the call's recorded arguments: kept where
                # the capture records what the model sent anyway.
                if redacts_governed_arguments(
                    telemetry_recorder, self.governance_engine is not None
                ):
                    result = _redact_tool_result_args(result)
                telemetry_result = result
                # A tool that asked for authority while it ran (a sandbox's
                # network) and failed waiting for it is waiting, not failing.
                waiting = result.get("status") == "error" and waiting_for_approval(
                    single_tool.tool_call_id
                )
                if result.get("status") == "error":
                    event_kwargs = {
                        "actor": telemetry_shape["actor"],
                        "output": telemetry_result,
                        "error": {
                            "type": "ToolError",
                            "message": result.get("message") or "Tool returned error",
                        },
                    }
                    if telemetry_shape["single_event"]:
                        event_kwargs["input"] = telemetry_input
                    error_event = await telemetry_recorder.emit_event(
                        telemetry_shape["error_event"],
                        **event_kwargs,
                        metadata={
                            **relationship_metadata,
                            # Authority the tool asked for while it ran (a
                            # sandbox command) and was refused: a denial in
                            # the trace, as in the run record (the 0.5.0rc3
                            # gate found them disagreeing).
                            "phase": "approval"
                            if waiting
                            else "authorization"
                            if result.get("governance_error_code")
                            not in (None, "invalid_arguments")
                            else "result",
                        },
                    )
                    outcome["tool_result_event_id"] = error_event.event_id
                    await telemetry_recorder.end_span(
                        span.span_id,
                        status=SpanStatus.SKIPPED if waiting else SpanStatus.ERROR,
                        output=telemetry_result,
                        error={
                            "type": "ToolError",
                            "message": result.get("message") or "Tool returned error",
                        },
                    )
                else:
                    event_kwargs = {
                        "actor": telemetry_shape["actor"],
                        "output": telemetry_result,
                    }
                    if telemetry_shape["single_event"]:
                        event_kwargs["input"] = telemetry_input
                    result_event = await telemetry_recorder.emit_event(
                        telemetry_shape["result_event"],
                        **event_kwargs,
                        metadata={**relationship_metadata, "phase": "result"},
                    )
                    outcome["tool_result_event_id"] = result_event.event_id
                    await telemetry_recorder.end_span(
                        span.span_id,
                        status=SpanStatus.OK,
                        output=telemetry_result,
                    )
                return result
            except asyncio.CancelledError:
                # Its own limit, not the run's deadline around it: that is a
                # cancellation, as the run record says (the 0.5.0rc6 gate: 13 s
                # into a 180 s limit it read "exceeded its time limit").
                if own_limit is not None and own_limit.reason == "timeout":
                    timeout_error = {
                        "type": "TimeoutError",
                        "message": "Tool execution exceeded its time limit",
                    }
                    # A function that had begun in a thread is still running:
                    # the trace says its effect may land after this record.
                    began = call_began(outcome.get("call_start"))
                    timeout_event = await telemetry_recorder.emit_event(
                        telemetry_shape["error_event"],
                        actor=telemetry_shape["actor"],
                        input=telemetry_input if telemetry_shape["single_event"] else None,
                        error=timeout_error,
                        metadata={
                            **relationship_metadata,
                            "phase": "timeout",
                            **({"may_still_complete": True} if began else {}),
                        },
                    )
                    outcome["tool_result_event_id"] = timeout_event.event_id
                    await telemetry_recorder.end_span(
                        span.span_id, status=SpanStatus.TIMEOUT, error=timeout_error
                    )
                else:
                    await telemetry_recorder.end_span(
                        span.span_id, status=SpanStatus.CANCELLED
                    )
                raise
            except (BudgetExhaustedForRun, RunAwaitingBudget):
                raise  # the run's to handle, not a failed call (B7-6)
            except Exception as exc:
                # Authority a tool asks for while it runs (a sandbox's
                # network) is decided like the call's own: an ask waits for a
                # person and a refusal is a denial, not a tool failure.
                phase = (
                    "approval"
                    if isinstance(exc, ApprovalRequiredError)
                    and waiting_for_approval(single_tool.tool_call_id)
                    else "authorization"
                    if isinstance(exc, GovernanceError)
                    else "exception"
                )
                if telemetry_shape["single_event"]:
                    exception_event = await telemetry_recorder.emit_event(
                        telemetry_shape["error_event"],
                        actor=telemetry_shape["actor"],
                        input=telemetry_input,
                        error={"type": exc.__class__.__name__, "message": str(exc)},
                        metadata={**relationship_metadata, "phase": phase},
                    )
                else:
                    exception_event = await telemetry_recorder.record_exception(
                        exc,
                        event_type=telemetry_shape["error_event"],
                        actor=telemetry_shape["actor"],
                        metadata={**relationship_metadata, "phase": phase},
                    )
                outcome["tool_result_event_id"] = exception_event.event_id
                await telemetry_recorder.end_span(
                    span.span_id,
                    status=SpanStatus.SKIPPED if phase == "approval" else SpanStatus.ERROR,
                    error={"type": exc.__class__.__name__, "message": str(exc)},
                )
                raise

    async def _authorize_single_tool(
        self,
        single_tool: ToolCallResult,
    ) -> GovernanceError | None:
        if self.governance_engine is None:
            return None
        if single_tool.tool_provider == "mcp" and not single_tool.tool_server:
            return PolicyDeniedError(
                "MCP tool execution requires a concrete server identity.",
                metadata={
                    "tool": single_tool.tool_name,
                    "tool_provider": single_tool.tool_provider,
                    "reason_code": "unknown_target",
                },
            )
        try:
            requests = tool_authority_requests(
                tool_name=single_tool.tool_name,
                tool_args=single_tool.tool_args,
                tool_provider=single_tool.tool_provider,
                tool_server=single_tool.tool_server,
                actor=self.agent_name,
                tool_call_id=single_tool.tool_call_id,
            )
            requests = self._with_folder_coverage(single_tool, requests)
            if not await authorize_repeat(self.governance_engine, single_tool, requests):
                await self.governance_engine.authorize_all(requests)
        except (GovernanceError, ValueError) as exc:
            if isinstance(exc, GovernanceError):
                return exc
            return ToolArgumentsInvalid(str(exc))
        return None

    def _with_folder_coverage(self, single_tool: ToolCallResult, requests: list) -> list:
        """Decide a folder operation by the files under it, before it runs.

        Deleting, moving or clearing a folder touches each file in it. A deny
        rule on one of them refuses the whole operation (its request is added,
        so the policy's own reason is what the model reads). Files under an ask
        rule are asked about once, as one approval that lists them, carried by
        the folder's own request if that asks, else by the first covered file's;
        once it is approved the files count as approved for this operation only
        (0.5.1, B5: such a folder was refused with "does not allow", though a
        person could have approved it)."""
        from omnicoreagent.core.workspace.files import (
            APPROVED_FOLDER_OPERATIONS,
            folder_operation_key,
        )
        from omnicoreagent.core.workspace.tools import FOLDER_CALLS_ATTRIBUTE
        from omnicoreagent.governance.models import PolicyEffect

        if single_tool.tool_provider != "workspace" or not requests:
            return requests
        tool = _registered_tool(single_tool)
        folder_calls = getattr(getattr(tool, "function", None), FOLDER_CALLS_ATTRIBUTE, None)
        if folder_calls is None:
            return requests
        APPROVED_FOLDER_OPERATIONS.set(frozenset())
        engine = self.governance_engine
        asked: list = []
        covered: list[str] = []
        for file_tool, file_args in folder_calls(single_tool.tool_name, single_tool.tool_args):
            for request in tool_authority_requests(
                tool_name=file_tool,
                tool_args=file_args,
                tool_provider="workspace",
                actor=self.agent_name,
                tool_call_id=single_tool.tool_call_id,
            ):
                effect = engine.evaluator.evaluate(engine.policy, request).effect
                if effect == PolicyEffect.ALLOW:
                    continue
                if effect != PolicyEffect.ASK:
                    return [*requests, request]
                asked.append(request)
                path = file_args.get("path") or file_args.get("old_path")
                if path not in covered:
                    covered.append(path)
        if not asked:
            return requests
        # Sorted, so the person reads the same list on every machine: the walk
        # follows the file system's own order, which differs between hosts
        # (the 0.5.1 server suite listed secret17 first).
        covered.sort()
        asked.sort(key=lambda request: str(request.target.path or ""))
        shown = covered[:_COVERED_FILES_SHOWN]
        if len(covered) > len(shown):
            shown.append(f"and {len(covered) - len(shown)} more")
        carrier = next(
            (r for r in requests if engine.evaluator.evaluate(engine.policy, r).effect == PolicyEffect.ASK),
            None,
        )
        extra = []
        if carrier is None:
            carrier = asked[0]
            carrier.metadata["arguments_digest"] = requests[0].metadata.get("arguments_digest")
            extra = [carrier]
        carrier.metadata["covered_files"] = shown
        carrier.metadata["covered_count"] = len(covered)
        APPROVED_FOLDER_OPERATIONS.set(
            frozenset({folder_operation_key(single_tool.tool_name, single_tool.tool_args)})
        )
        return [*requests, *extra]

    def _governance_error_result(
        self, *, single_tool: ToolCallResult, governance_error: GovernanceError
    ) -> dict[str, Any]:
        return {
            "tool_name": single_tool.tool_name,
            "args": {},
            "status": "error",
            "data": None,
            "message": (
                f"Waiting for a person's approval: {governance_error}"
                if isinstance(governance_error, ApprovalRequiredError)
                and waiting_for_approval(single_tool.tool_call_id)
                else f"Not approved: {governance_error}"
                if isinstance(governance_error, ApprovalRequiredError)
                and (getattr(governance_error, "metadata", None) or {}).get("resolved_by")
                else f"Refused: this call needs a person's approval and none can be asked: {governance_error}"
                if isinstance(governance_error, ApprovalRequiredError)
                else str(governance_error)
                if isinstance(governance_error, RepeatRefused)
                else f"Invalid arguments for {single_tool.tool_name}: {governance_error}"
                if isinstance(governance_error, ToolArgumentsInvalid)
                else f"Governance denied tool execution: {governance_error}"
            ),
            "governance_error_code": getattr(
                governance_error, "code", type(governance_error).__name__
            ),
            "governance": getattr(governance_error, "metadata", {}),
        }


# How many covered files an approval lists before saying "and N more".
_COVERED_FILES_SHOWN = 10


def _registered_tool(single_tool: ToolCallResult) -> Any:
    """The registry entry a call will run, when its executor is a local one."""
    registry = getattr(getattr(single_tool.tool_executor, "tool_handler", None), "local_tools", None)
    get_tool = getattr(registry, "get_tool", None)
    return get_tool(single_tool.tool_name) if callable(get_tool) else None


def _tool_telemetry_shape(single_tool: ToolCallResult) -> dict[str, Any]:
    if single_tool.tool_provider == "mcp":
        return {
            "span_kind": "mcp.tool.call",
            "call_event": "mcp_tool_call",
            "result_event": "mcp_tool_result",
            "error_event": "mcp_tool_error",
            "single_event": False,
            "actor": TelemetryActor(
                type=ActorType.MCP_SERVER,
                name=single_tool.tool_server or single_tool.tool_name,
            ),
        }
    workspace_shape = _workspace_tool_telemetry_shape(single_tool.tool_name)
    if single_tool.tool_provider == "workspace" and workspace_shape is not None:
        return workspace_shape
    artifact_shape = _artifact_tool_telemetry_shape(single_tool.tool_name)
    if single_tool.tool_provider == "artifact" and artifact_shape is not None:
        return artifact_shape
    return {
        "span_kind": "tool.call",
        "call_event": "tool_call",
        "result_event": "tool_result",
        "error_event": "tool_error",
        "single_event": False,
        "actor": TelemetryActor(type=ActorType.TOOL, name=single_tool.tool_name),
    }


def _workspace_tool_telemetry_shape(tool_name: str) -> dict[str, Any] | None:
    if tool_name not in {
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "insert_file",
        "delete_file",
        "move_file",
        "clear_files",
        "glob",
        "grep",
    }:
        return None
    if tool_name in {"ls", "read_file", "glob", "grep"}:
        span_kind = "workspace.read"
        event = "workspace_read"
    elif tool_name in {"delete_file", "clear_files"}:
        span_kind = "workspace.delete"
        event = "workspace_delete"
    else:
        span_kind = "workspace.write"
        event = "workspace_write"
    return {
        "span_kind": span_kind,
        "call_event": event,
        "result_event": event,
        "error_event": event,
        "single_event": True,
        "actor": TelemetryActor(type=ActorType.WORKSPACE, name=tool_name),
    }


def _artifact_tool_telemetry_shape(tool_name: str) -> dict[str, Any] | None:
    if tool_name not in {
        "read_artifact",
        "tail_artifact",
        "search_artifact",
        "list_artifacts",
    }:
        return None
    return {
        "span_kind": "workspace.read",
        "call_event": "workspace_read",
        "result_event": "workspace_read",
        "error_event": "workspace_read",
        "single_event": True,
        "actor": TelemetryActor(type=ActorType.WORKSPACE, name=tool_name),
    }


def _redact_tool_result_args(result: dict[str, Any]) -> dict[str, Any]:
    if "args" not in result:
        return result
    sanitized = dict(result)
    sanitized["args"] = "[REDACTED]"
    return sanitized


async def _charge_once_allowed(budgets, single_tool) -> None:
    """Charge a call that was allowed; if the budget refuses, keep its approval."""
    from omnicoreagent.core.runs import current_run

    try:
        await _charge_before_the_call(budgets, single_tool)
    except (BudgetExhaustedForRun, RunAwaitingBudget):
        run = current_run()
        if run is not None and getattr(run, "enabled", False):
            await run.keep_approvals_for(single_tool.tool_call_id)
        raise


async def _charge_before_the_call(budgets, single_tool=None) -> None:
    """Count the call; a refusal here means the tool never ran.

    Marked so, a refused call of a parallel turn is recorded as not run and
    runs once a person tops the budget up; recorded as started, it was an
    unknown outcome and never ran (the 0.5.0rc5 gate).
    """
    from omnicoreagent.core.runs import current_run
    from omnicoreagent.governance.calls import on_behalf_of

    run = current_run()
    if (
        single_tool is not None
        and run is not None
        and getattr(run, "enabled", False)
        and await run.take_continuation(single_tool.tool_call_id)
    ):
        return  # continues a call already counted (a parked delegation)
    try:
        if single_tool is not None:
            # Named, so a refusal repeated after a crash counts once.
            with on_behalf_of(single_tool.tool_call_id, single_tool.tool_name, single_tool.tool_provider):
                await budgets.charge("tool_calls", 1)
        else:
            await budgets.charge("tool_calls", 1)
    except Exception as stop:
        stop.before_the_call = True
        raise

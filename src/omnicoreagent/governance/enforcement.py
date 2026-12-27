from __future__ import annotations

import asyncio
from datetime import timedelta

from omnicoreagent.core.telemetry import TelemetryRecorder
from omnicoreagent.governance.commands import approval_metadata
from omnicoreagent.governance.approvals import ApprovalResolver
from omnicoreagent.governance.errors import (
    ApprovalInvalidError,
    ApprovalExpiredError,
    ApprovalRequiredError,
    AuditRequiredError,
    BudgetExceededError,
    PolicyDeniedError,
    PolicyEvaluationError,
    SandboxRequiredError,
    UnknownCapabilityError,
)
from omnicoreagent.governance.evaluator import PolicyEvaluator
from omnicoreagent.governance.hashing import attach_policy_hash
from omnicoreagent.governance.models import (
    ApprovalRequest,
    ApprovalResult,
    AuthorityRequest,
    PolicyDecision,
    PolicyEffect,
    PolicyEnvelope,
    ReasonCode,
    utc_now,
)
from omnicoreagent.governance.telemetry import (
    emit_approval_request,
    emit_approval_result,
    emit_policy_decision,
    emit_policy_request,
    emit_policy_violation,
)
from omnicoreagent.sandbox.base import SandboxRuntime


def _approval_metadata(request: AuthorityRequest) -> dict:
    """What an approval shows: the request's own metadata, and a warning when
    an earlier call of this run may already have done what this one asks."""
    from omnicoreagent.core.runs import current_run, earlier_calls

    metadata = approval_metadata(request)
    run = current_run()
    if run is not None and metadata.get("tool_name"):
        metadata["earlier_calls"], metadata["warning"] = earlier_calls(
            run.record,
            tool_name=metadata["tool_name"],
            tool_call_id=metadata.get("tool_call_id"),
            arguments_digest=metadata.get("arguments_digest"),
        )
    return metadata


class GovernanceEngine:
    def __init__(
        self,
        policy: PolicyEnvelope,
        *,
        evaluator: PolicyEvaluator | None = None,
        approval_resolver: ApprovalResolver | None = None,
        telemetry_recorder: TelemetryRecorder | None = None,
        sandbox_runtime=None,
        sandbox_manifest=None,
        workspace_bridge: dict | None = None,
        allow_test_sandbox_runtime: bool = False,
        allow_static_high_risk_approvals: bool = False,
        uncertain_repeat: str = "ask",
    ) -> None:
        self.policy = policy
        if not self.policy.provenance.policy_hash:
            attach_policy_hash(self.policy)
        self.evaluator = evaluator or PolicyEvaluator()
        self.approval_resolver = approval_resolver
        self.telemetry_recorder = telemetry_recorder
        self.sandbox_runtime = sandbox_runtime
        # What each run's sandbox is; None means the runtime's default.
        self.sandbox_manifest = sandbox_manifest
        # What the workspace bridge copies into and out of each sandbox.
        self.workspace_bridge = dict(workspace_bridge or {})
        self.allow_test_sandbox_runtime = allow_test_sandbox_runtime
        self.allow_static_high_risk_approvals = allow_static_high_risk_approvals
        # What happens to an allowed call that may repeat one whose outcome was
        # lost: "ask", "skip" or "off" (core/tools/uncertain_repeat.py).
        self.uncertain_repeat = uncertain_repeat
        self._budget_lock = asyncio.Lock()

    async def evaluate(
        self, request: AuthorityRequest, *, record_allow: bool = True
    ) -> PolicyDecision:
        if record_allow:
            await emit_policy_request(self.telemetry_recorder, request)
        try:
            decision = self.evaluator.evaluate(self.policy, request)
        except Exception as exc:  # noqa: BLE001 - governance must fail closed.
            if not record_allow:
                await emit_policy_request(self.telemetry_recorder, request)
            decision = PolicyDecision(
                effect=PolicyEffect.DENY,
                request_id=request.request_id,
                policy_id=self.policy.policy_id,
                policy_hash=self.policy.provenance.policy_hash,
                reason_code=ReasonCode.POLICY_ERROR,
                reason=str(exc) or "Policy evaluation failed closed.",
            )
            await emit_policy_decision(
                self.telemetry_recorder, decision, request=request
            )
            if isinstance(exc, PolicyEvaluationError):
                raise
            raise PolicyEvaluationError(
                decision.reason,
                metadata=_decision_metadata(decision),
            ) from exc
        repeat = request.metadata.get("uncertain_repeat")
        if repeat and decision.effect == PolicyEffect.ALLOW:
            decision.effect = PolicyEffect.ASK
            decision.reason_code = ReasonCode.UNCERTAIN_REPEAT
            decision.reason = repeat
        audited = decision.constraints.strict_telemetry or decision.constraints.audit_required
        if not record_allow:
            if decision.effect == PolicyEffect.ALLOW and not audited:
                return decision
            await emit_policy_request(self.telemetry_recorder, request)
        await emit_policy_decision(
            self.telemetry_recorder,
            decision,
            request=request,
            strict=audited,
        )
        return decision

    async def authorize(self, request: AuthorityRequest) -> PolicyDecision:
        decisions = await self.authorize_all([request])
        return decisions[0]

    async def authorize_all(
        self,
        requests: list[AuthorityRequest],
        *,
        record_allows: bool = True,
    ) -> list[PolicyDecision]:
        """Authorize every request, or raise at the first refused.

        ``record_allows=False`` is for routine checks a caller summarizes
        itself (the sandbox workspace bridge checks each file it copies):
        an allowed request is then not recorded on its own. A refusal, an
        ask, a failure, and anything the policy says to audit always are.
        """
        return await self._authorize_all(
            requests, sandbox_route=False, record_allows=record_allows
        )

    async def authorize_sandboxed(self, request: AuthorityRequest) -> PolicyDecision:
        decisions = await self.authorize_all_sandboxed([request])
        return decisions[0]

    async def authorize_all_sandboxed(
        self,
        requests: list[AuthorityRequest],
    ) -> list[PolicyDecision]:
        return await self._authorize_all(requests, sandbox_route=True)

    async def _authorize_all(
        self,
        requests: list[AuthorityRequest],
        *,
        sandbox_route: bool,
        record_allows: bool = True,
    ) -> list[PolicyDecision]:
        if not requests:
            return []

        async with self._budget_lock:
            budget_decision = self._budget_exceeded_decision(requests)
            if budget_decision is not None:
                await emit_policy_decision(self.telemetry_recorder, budget_decision)
                raise BudgetExceededError(
                    budget_decision.reason,
                    metadata=_decision_metadata(budget_decision),
                )
            decisions = [
                await self.evaluate(request, record_allow=record_allows)
                for request in requests
            ]
            self._require_audit_channel(decisions)
            self._raise_first_denied(decisions, requests)
            for decision in decisions:
                await self._raise_if_sandbox_required_without_route(
                    decision, sandbox_route
                )

            ask_indexes = [
                index
                for index, decision in enumerate(decisions)
                if decision.effect == PolicyEffect.ASK
            ]
            if not ask_indexes:
                await self._consume_budget_or_raise_many(requests)
                return decisions

        for index in ask_indexes:
            decisions[index] = await self._resolve_approval(
                requests[index],
                decisions[index],
                emit_decision=False,
            )

        async with self._budget_lock:
            for decision in decisions:
                await self._raise_if_sandbox_required_without_route(
                    decision, sandbox_route
                )
            await self._consume_budget_or_raise_many(requests)
            for index in ask_indexes:
                await emit_policy_decision(
                    self.telemetry_recorder,
                    decisions[index],
                    request=requests[index],
                    strict=(
                        decisions[index].constraints.strict_telemetry
                        or decisions[index].constraints.audit_required
                    ),
                )
        return decisions

    async def _raise_if_sandbox_required_without_route(
        self,
        decision: PolicyDecision,
        sandbox_route: bool,
    ) -> None:
        if not decision.constraints.sandbox_required:
            return
        if sandbox_route and self._sandbox_runtime_satisfies_required_boundary():
            return
        metadata = _decision_metadata(
            decision,
            reason_code=ReasonCode.SANDBOX_REQUIRED,
        )
        metadata["sandbox_provider"] = getattr(self.sandbox_runtime, "provider", None)
        metadata["sandbox_route"] = sandbox_route
        await emit_policy_violation(
            self.telemetry_recorder,
            decision,
            reason_code=ReasonCode.SANDBOX_REQUIRED.value,
            metadata=metadata,
            strict=_decision_requires_strict_audit(decision),
        )
        raise SandboxRequiredError(
            "Policy requires routing through the sandbox execution boundary.",
            metadata=metadata,
        )

    def _sandbox_runtime_satisfies_required_boundary(self) -> bool:
        if not isinstance(self.sandbox_runtime, SandboxRuntime):
            return False
        if not getattr(self.sandbox_runtime, "supports_required_sandbox", False):
            return False
        if getattr(self.sandbox_runtime, "is_test_adapter", False):
            return self.allow_test_sandbox_runtime
        return True

    def sandbox_runtime_can_execute(self) -> bool:
        """Whether commands can be routed to the configured runtime at all.

        An isolating runtime qualifies when it satisfies the required-sandbox
        boundary. A runtime that runs commands on this machine ("host") also
        qualifies: its commands are authorized as host execution, and any rule
        that requires a sandbox still refuses them.
        """
        runtime = self.sandbox_runtime
        if not isinstance(runtime, SandboxRuntime):
            return False
        if not getattr(runtime, "supports_execution", False):
            return False
        if self._sandbox_runtime_satisfies_required_boundary():
            return True
        return getattr(runtime, "execution_surface", "sandbox") == "host" and not getattr(
            runtime, "is_test_adapter", False
        )

    def _raise_first_denied(
        self, decisions: list[PolicyDecision], requests: list[AuthorityRequest] | None = None
    ) -> None:
        for index, decision in enumerate(decisions):
            if decision.effect != PolicyEffect.DENY:
                continue
            metadata = _decision_metadata(decision)
            if requests is not None and index < len(requests):
                # Which capability was refused: OmniServe's 403 said null
                # (the 0.5.0rc4 gate). Include the refused target path too so
                # folder operations report which protected file caused the deny.
                metadata["capability"] = requests[index].capability
                target_path = getattr(getattr(requests[index], "target", None), "path", None)
                if target_path:
                    metadata["path"] = target_path
            if decision.reason_code == ReasonCode.BUDGET_EXCEEDED:
                raise BudgetExceededError(decision.reason, metadata=metadata)
            if decision.reason_code == ReasonCode.UNKNOWN_CAPABILITY:
                raise UnknownCapabilityError(decision.reason, metadata=metadata)
            raise PolicyDeniedError(decision.reason, metadata=metadata)

    async def _resolve_approval(
        self,
        request: AuthorityRequest,
        decision: PolicyDecision,
        *,
        emit_decision: bool = True,
    ) -> PolicyDecision:
        approval = ApprovalRequest(
            request_id=request.request_id,
            decision_id=decision.decision_id,
            capability=request.capability,
            actor=request.actor,
            target=request.target,
            provider=request.provider,
            execution_surface=request.execution_surface,
            risk_level=request.risk_level,
            data_classes=list(request.data_classes),
            method=request.method,
            host=request.host,
            mcp_server=request.mcp_server,
            reason=decision.reason,
            expires_at=(
                utc_now() + timedelta(seconds=decision.constraints.approval_expires_seconds)
                if decision.constraints.approval_expires_seconds is not None
                else None
            ),
            metadata=_approval_metadata(request),
        )
        already_asked = getattr(self.approval_resolver, "already_asked", None)
        if already_asked is None or not already_asked(approval):
            await emit_approval_request(
                self.telemetry_recorder,
                approval,
                strict=_decision_requires_strict_audit(decision),
            )
        if self.approval_resolver is None:
            decision.approval_id = approval.approval_id
            raise ApprovalRequiredError(
                decision.reason or "Approval required.",
                metadata={
                    **_decision_metadata(
                        decision,
                        reason_code=ReasonCode.APPROVAL_REQUIRED,
                    ),
                    # Which request asked: a caller refused outside a run
                    # (an HTTP request) must know what to allow.
                    "capability": request.capability,
                },
            )
        if (
            request.risk_level in {"high", "critical"}
            and getattr(self.approval_resolver, "is_static", False)
            and not self.allow_static_high_risk_approvals
        ):
            decision.approval_id = approval.approval_id
            raise ApprovalRequiredError(
                "Static approvals are not allowed for high-risk requests.",
                metadata=_decision_metadata(
                    decision,
                    reason_code=ReasonCode.APPROVAL_REQUIRED,
                ),
            )
        result = await self.approval_resolver.resolve(approval)
        if result is None:
            decision.approval_id = approval.approval_id
            raise ApprovalRequiredError(
                decision.reason or "Approval required.",
                metadata={
                    **_decision_metadata(
                        decision,
                        reason_code=ReasonCode.APPROVAL_REQUIRED,
                    ),
                    "capability": request.capability,
                },
            )
        if not isinstance(result, ApprovalResult):
            raise ApprovalInvalidError(
                "Approval resolver must return an ApprovalResult.",
                metadata=_decision_metadata(
                    decision,
                    reason_code=ReasonCode.APPROVAL_REQUIRED,
                ),
            )
        await emit_approval_result(
            self.telemetry_recorder,
            approval,
            result,
            strict=_decision_requires_strict_audit(decision),
        )
        if result.approval_id != approval.approval_id:
            raise ApprovalInvalidError(
                "Approval result does not match the requested approval.",
                metadata={
                    **_decision_metadata(
                        decision,
                        reason_code=ReasonCode.APPROVAL_REQUIRED,
                    ),
                    "expected_approval_id": approval.approval_id,
                    "received_approval_id": result.approval_id,
                },
            )
        if not result.approved:
            # The answer is a decision, recorded like an approval: a deny by
            # the person, or by the system when nobody decided in time.
            expired = bool((result.metadata or {}).get("expired"))
            decision.effect = PolicyEffect.DENY
            decision.reason_code = ReasonCode.EXPIRED_POLICY if expired else ReasonCode.DENIED
            decision.reason = result.reason or decision.reason
            decision.approval_id = approval.approval_id
            decision.metadata["denied_by"] = result.resolved_by
            decision.metadata["decided_approval_id"] = (
                (result.metadata or {}).get("recorded_approval_id") or result.approval_id
            )
            await emit_policy_decision(
                self.telemetry_recorder,
                decision,
                request=request,
                strict=_decision_requires_strict_audit(decision),
            )
            raise ApprovalRequiredError(
                result.reason if result is not None and result.reason else decision.reason,
                metadata={
                    **_decision_metadata(
                        decision,
                        reason_code=ReasonCode.APPROVAL_REQUIRED,
                    ),
                    # Answered, and not approved: by a person, or by the
                    # system when the approval expired.
                    "resolved_by": result.resolved_by,
                },
            )
        if approval.expires_at is not None and result.resolved_at > approval.expires_at:
            decision.approval_id = approval.approval_id
            raise ApprovalExpiredError(
                "Approval expired before it was resolved.",
                metadata=_decision_metadata(
                    decision,
                    reason_code=ReasonCode.EXPIRED_POLICY,
                ),
            )
        decision.effect = PolicyEffect.ALLOW
        decision.approval_id = result.approval_id
        decision.reason_code = ReasonCode.APPROVED
        decision.reason = result.reason or "Approved by resolver."
        decision.metadata["approved_by"] = result.resolved_by
        # The approval the person decided: a resumed call asks again under a
        # new id, and the answer is the recorded one's.
        decision.metadata["decided_approval_id"] = (
            (result.metadata or {}).get("recorded_approval_id") or result.approval_id
        )
        if emit_decision:
            await emit_policy_decision(
                self.telemetry_recorder,
                decision,
                strict=_decision_requires_strict_audit(decision),
            )
        return decision

    def _require_audit_channel(self, decisions: list[PolicyDecision]) -> None:
        for decision in decisions:
            if not decision.constraints.audit_required:
                continue
            recorder = self.telemetry_recorder
            active_context = (
                recorder.current_context()
                if recorder is not None
                and hasattr(recorder, "current_context")
                else None
            )
            if recorder is not None and active_context is not None:
                continue
            raise AuditRequiredError(
                "Policy requires an active telemetry trace for authority audit.",
                metadata=_decision_metadata(
                    decision,
                    reason_code=ReasonCode.POLICY_ERROR,
                ),
            )

    def _consume_budget(self, request: AuthorityRequest) -> None:
        budget = self.policy.budget
        if budget is None:
            return
        budget.used_requests += 1
        budget.used_cost += request.budget_cost

    async def _consume_budget_or_raise(self, request: AuthorityRequest) -> None:
        await self._consume_budget_or_raise_many([request])

    async def _consume_budget_or_raise_many(
        self,
        requests: list[AuthorityRequest],
    ) -> None:
        decision = self._budget_exceeded_decision(requests)
        if decision is not None:
            await emit_policy_decision(self.telemetry_recorder, decision)
            raise BudgetExceededError(
                decision.reason,
                metadata=_decision_metadata(decision),
            )
        for request in requests:
            self._consume_budget(request)

    def _budget_exceeded_decision(
        self,
        requests: list[AuthorityRequest],
    ) -> PolicyDecision | None:
        request = requests[0]
        budget = self.policy.budget
        if budget is None:
            return None
        request_count = len(requests)
        budget_cost = sum(item.budget_cost for item in requests)
        if (
            budget.max_requests is not None
            and budget.used_requests + request_count > budget.max_requests
        ):
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                request_id=request.request_id,
                policy_id=self.policy.policy_id,
                policy_hash=self.policy.provenance.policy_hash,
                reason_code=ReasonCode.BUDGET_EXCEEDED,
                reason="Policy request budget exceeded.",
            )
        if (
            budget.max_cost is not None
            and budget.used_cost + budget_cost > budget.max_cost
        ):
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                request_id=request.request_id,
                policy_id=self.policy.policy_id,
                policy_hash=self.policy.provenance.policy_hash,
                reason_code=ReasonCode.BUDGET_EXCEEDED,
                reason="Policy cost budget exceeded.",
            )
        return None


def _decision_metadata(
    decision: PolicyDecision,
    *,
    reason_code: ReasonCode | None = None,
) -> dict[str, object]:
    return {
        "request_id": decision.request_id,
        "decision_id": decision.decision_id,
        "policy_id": decision.policy_id,
        "policy_hash": decision.policy_hash,
        "reason_code": (reason_code or decision.reason_code).value,
        "matched_rule_ids": list(decision.matched_rule_ids),
    }


def _decision_requires_strict_audit(decision: PolicyDecision) -> bool:
    return bool(
        decision.constraints.strict_telemetry or decision.constraints.audit_required
    )

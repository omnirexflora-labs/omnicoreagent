from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from enum import Enum
import math
from numbers import Real
from typing import Any
from uuid import uuid4


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def governance_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


# Budgets are read here; what they count lives in ``core.budgets``.
BUDGET_SCOPES = ("request", "session", "agent", "application")
BUDGET_EXHAUSTED_ACTIONS = frozenset({"pause", "terminate"})


class PolicyEffect(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


class PolicyMode(str, Enum):
    PERMISSIVE = "permissive"
    INTERACTIVE = "interactive"
    STRICT = "strict"


class PolicyProfile(str, Enum):
    PERMISSIVE_DEV = "permissive-dev"
    INTERACTIVE_DEV = "interactive-dev"
    STRICT_PRODUCTION = "strict-production"


class ReasonCode(str, Enum):
    MATCHED_ALLOW = "matched_allow"
    MATCHED_DENY = "matched_deny"
    MATCHED_ASK = "matched_ask"
    # An ask a person answered: allowed by them, not by a rule.
    APPROVED = "approved"
    # A person answered an ask with no.
    DENIED = "denied"
    UNKNOWN_CAPABILITY = "unknown_capability"
    UNKNOWN_TARGET = "unknown_target"
    POLICY_ERROR = "policy_error"
    APPROVAL_REQUIRED = "approval_required"
    SANDBOX_REQUIRED = "sandbox_required"
    BUDGET_EXCEEDED = "budget_exceeded"
    EXPIRED_POLICY = "expired_policy"
    # Allowed by the policy, but it may repeat a call whose outcome was lost:
    # a person is asked (governance_config["uncertain_repeat"]).
    UNCERTAIN_REPEAT = "uncertain_repeat"
    # A shell command whose effect could not be proven (a parse error, eval,
    # piping into a shell...): no command rule could allow it.
    COMMAND_OPAQUE = "command_opaque"
    # The runtime's own listing of a sandbox after a command, allowed because
    # the command that triggered it was: no rule matched it, none was needed.
    FOLLOWS_COMMAND = "follows_command"


class PolicySource(str, Enum):
    DEFAULT = "default"
    FILE = "file"
    CODE = "code"
    REMOTE = "remote"
    INHERITED = "inherited"


class DescriptorSource(str, Enum):
    BUILTIN = "builtin"
    APP_CODE = "app_code"
    MCP_SCHEMA = "mcp_schema"
    GENERATED = "generated"
    USER_CONFIG = "user_config"


class DescriptorTrust(str, Enum):
    TRUSTED = "trusted"
    UNTRUSTED = "untrusted"
    INFERRED = "inferred"


RISK_LEVELS = frozenset({"low", "medium", "high", "critical"})


@dataclass
class PolicyProvenance:
    source: PolicySource | str = PolicySource.DEFAULT
    source_ref: str | None = None
    created_by: str | None = None
    loaded_at: datetime = field(default_factory=utc_now)
    policy_hash: str = ""
    parent_policy_id: str | None = None

    def __post_init__(self) -> None:
        self.source = PolicySource(self.source)


@dataclass
class PolicyConstraints:
    sandbox_required: bool = False
    audit_required: bool = False
    strict_telemetry: bool = False
    approval_expires_seconds: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.sandbox_required = _strict_bool(
            self.sandbox_required, "sandbox_required"
        )
        self.audit_required = _strict_bool(self.audit_required, "audit_required")
        self.strict_telemetry = _strict_bool(
            self.strict_telemetry, "strict_telemetry"
        )
        if self.approval_expires_seconds is not None:
            self.approval_expires_seconds = _non_negative_int(
                self.approval_expires_seconds,
                "approval_expires_seconds",
                minimum=1,
            )
        if not isinstance(self.metadata, dict):
            raise ValueError("constraints.metadata must be a dict")


# Every surface a request is made on (governance/capabilities.py, the sandbox
# runtimes, background and serve): what a rule's conditions can name. memory
# and telemetry are reserved with their capability namespaces.
EXECUTION_SURFACES = frozenset({
    "tool", "code", "workspace", "artifact", "mcp", "sandbox", "host", "network",
    "filesystem", "secret", "secret_broker", "background", "serve", "subagent",
    "memory", "telemetry",
})


@dataclass
class PolicyRuleConditions:
    risk_level: list[str] | None = None
    data_classes: list[str] | None = None
    provider: str | None = None
    execution_surface: str | None = None
    # The rule does not match requests on these surfaces (for example, an ask
    # rule for process execution that should not apply inside a sandbox).
    exclude_execution_surface: list[str] | None = None
    # The rule does not match these capabilities (glob patterns).
    exclude_capability: list[str] | None = None
    mcp_server: str | None = None
    method: str | None = None
    host: str | None = None

    def __post_init__(self) -> None:
        if self.risk_level is not None:
            self.risk_level = _risk_levels(self.risk_level, "risk_level")
        if self.exclude_execution_surface is not None:
            self.exclude_execution_surface = _string_list(
                self.exclude_execution_surface, "exclude_execution_surface"
            )
        # A misspelt surface never matched, and a deny rule on "Tool"
        # silently denied nothing (the 0.5.0rc5 gate).
        for surface in [self.execution_surface, *(self.exclude_execution_surface or [])]:
            if surface is not None and surface not in EXECUTION_SURFACES:
                raise ValueError(
                    f"unknown execution surface {surface!r}; one of: "
                    f"{', '.join(sorted(EXECUTION_SURFACES))}"
                )
        if self.exclude_capability is not None:
            self.exclude_capability = _string_list(
                self.exclude_capability, "exclude_capability"
            )
            # A misspelt exclusion excluded nothing and so widened its rule
            # (the 0.5.0rc6 gate: "*" minus "proces.exec" allowed process.exec).
            for name in self.exclude_capability:
                problem = _capability_problem(name)
                if problem:
                    raise ValueError(f"exclude_capability {name!r}: {problem}")
        if self.data_classes is not None:
            self.data_classes = _string_list(self.data_classes, "data_classes")
        for name in ("provider", "execution_surface", "mcp_server", "method", "host"):
            value = getattr(self, name)
            if value is not None:
                setattr(self, name, _non_empty_string(value, name))


@dataclass
class TargetMatcher:
    path: str | None = None
    host: str | None = None
    resource: str | None = None
    tool_name: str | None = None
    mcp_server: str | None = None

    def __post_init__(self) -> None:
        for name in ("path", "host", "resource", "tool_name", "mcp_server"):
            value = getattr(self, name)
            if value is not None:
                setattr(self, name, _non_empty_string(value, name))


@dataclass
class CommandMatcher:
    """What a rule matches in a shell command: its first words (see
    governance/commands.py).

    ``prefix``: the program's name, then later words, each a literal or a list
    of alternatives: ``["git", ["push", "reset"]]``. ``program``: shorthand for
    a prefix of one word, or a list of alternatives for it. Words are literal:
    a rule decides when to ask, and the sandbox what a command can touch.
    """

    prefix: list[Any] | None = None
    program: str | list[str] | None = None
    # Removed with the simple policy (engineering/architecture/
    # simple-policy-plan.md); named only so a rule using them is told why.
    args_any: Any = None
    redirect: Any = None
    env: Any = None

    def __post_init__(self) -> None:
        for removed in ("args_any", "redirect", "env"):
            if getattr(self, removed) is not None:
                raise ValueError(
                    f"command.{removed} was removed: command rules are prefix rules, such "
                    'as {"prefix": ["rm", "-rf"]}; what a command can touch is the '
                    "sandbox's to decide"
                )
        if (self.program is None) == (self.prefix is None):
            raise ValueError("command needs a prefix, or a program as shorthand for one")
        if self.program is not None:
            self.prefix = [self.program]
        if not isinstance(self.prefix, list) or not self.prefix:
            raise ValueError("command.prefix must be a non-empty list of words")
        self.prefix = [_literal_word(token) for token in self.prefix]


def _literal_word(token: Any) -> str | list[str]:
    words = [token] if isinstance(token, str) else token
    if not isinstance(words, list) or not words:
        raise ValueError("command.prefix: each word is a string or a list of alternatives")
    for word in words:
        if not isinstance(word, str) or not word.strip():
            raise ValueError("command.prefix: each word is a non-empty string")
        if any(ch in word for ch in "*?["):
            raise ValueError(
                f"command.prefix word {word!r}: words are literal; list alternatives instead"
            )
    return token if isinstance(token, str) else list(words)


# Named by the built-in profiles' rules (memory.*, telemetry.*) though no
# authority request carries them today; kept so those profiles and their
# policy hashes stay as published.
_RESERVED_NAMESPACES = ("memory.", "telemetry.")


def _capability_problem(name: str) -> str | None:
    """Why a capability name or pattern names nothing, or None when it does."""
    from fnmatch import fnmatchcase

    from omnicoreagent.governance.capabilities import CAPABILITIES

    if name in CAPABILITIES or name.startswith(_RESERVED_NAMESPACES):
        return None
    if any(ch in name for ch in "*?["):
        if any(fnmatchcase(known, name) for known in CAPABILITIES):
            return None
        return "matches no capability"
    return "unknown capability"


def _from_mapping(cls: type, value: dict[str, Any], rule_id: str, part: str) -> Any:
    """Build one part of a rule from a dict, naming a misspelt key (a raw
    `__init__() got an unexpected keyword argument` told the author neither
    the rule nor the part: the 0.5.0rc1 and rc2 gates)."""
    from dataclasses import fields

    unknown = sorted(set(value) - {f.name for f in fields(cls)})
    if unknown:
        raise ValueError(f"rule {rule_id}: {part} has unknown key(s) {', '.join(unknown)}")
    return cls(**value)


@dataclass
class PolicyRule:
    rule_id: str
    effect: PolicyEffect | str
    capability: str
    target: TargetMatcher | dict[str, Any] | None = None
    conditions: PolicyRuleConditions | dict[str, Any] | None = None
    constraints: PolicyConstraints | dict[str, Any] = field(default_factory=PolicyConstraints)
    reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # A rule on the text of a shell command (process.exec only), and commands it
    # must and must not match, checked when the policy loads.
    command: CommandMatcher | dict[str, Any] | None = None
    examples: dict[str, list[str]] | None = None

    def __post_init__(self) -> None:
        self.rule_id = _non_empty_string(self.rule_id, "rule_id")
        self.effect = PolicyEffect(self.effect)
        self.capability = _non_empty_string(self.capability, "capability")
        if isinstance(self.target, dict):
            self.target = _from_mapping(TargetMatcher, self.target, self.rule_id, "target")
        elif self.target is not None and not isinstance(self.target, TargetMatcher):
            raise ValueError("rule.target must be a TargetMatcher or dict")
        if isinstance(self.conditions, dict):
            self.conditions = _from_mapping(
                PolicyRuleConditions, self.conditions, self.rule_id, "conditions"
            )
        elif self.conditions is not None and not isinstance(
            self.conditions, PolicyRuleConditions
        ):
            raise ValueError("rule.conditions must be PolicyRuleConditions or dict")
        if isinstance(self.constraints, dict):
            self.constraints = _from_mapping(
                PolicyConstraints, self.constraints, self.rule_id, "constraints"
            )
        elif not isinstance(self.constraints, PolicyConstraints):
            raise ValueError("rule.constraints must be PolicyConstraints or dict")
        if not isinstance(self.metadata, dict):
            raise ValueError("rule.metadata must be a dict")
        if isinstance(self.command, dict):
            self.command = _from_mapping(CommandMatcher, self.command, self.rule_id, "command")
        elif self.command is not None and not isinstance(self.command, CommandMatcher):
            raise ValueError("rule.command must be a CommandMatcher or dict")
        if self.command is not None:
            from fnmatch import fnmatchcase

            if not fnmatchcase("process.exec", self.capability):
                raise ValueError(
                    f"rule {self.rule_id}: a command matcher applies only to process.exec, "
                    f"not {self.capability}"
                )
            if self.effect != PolicyEffect.ALLOW and (self.command.redirect or self.command.env):
                raise ValueError(
                    f"rule {self.rule_id}: command.redirect and command.env are for allow rules"
                )
        if self.examples is not None:
            self._check_examples()
        self._check_capability()

    def _check_capability(self) -> None:
        # A misspelt capability built without a word and never matched: a
        # deny rule on "tool.locall.call" silently denied nothing (the
        # 0.5.0rc4 gate). A pattern must name at least one capability.
        problem = _capability_problem(self.capability)
        if problem == "matches no capability":
            raise ValueError(
                f"rule {self.rule_id}: capability pattern {self.capability!r} matches no capability"
            )
        if problem:
            raise ValueError(
                f"rule {self.rule_id}: unknown capability {self.capability!r}; the capabilities "
                "are listed in the policy reference"
            )

    def _check_examples(self) -> None:
        from omnicoreagent.governance.commands import rule_example_holds

        if self.command is None:
            raise ValueError(f"rule {self.rule_id}: examples need a command matcher")
        if not isinstance(self.examples, dict) or set(self.examples) - {"match", "not_match"}:
            raise ValueError(f"rule {self.rule_id}: examples takes match and not_match lists")
        effect = self.effect.value
        for example in _string_list(self.examples.get("match", []), "examples.match"):
            if not rule_example_holds(effect, self.command, example):
                raise ValueError(f"rule {self.rule_id} does not match its example {example!r}")
        for example in _string_list(self.examples.get("not_match", []), "examples.not_match"):
            if rule_example_holds(effect, self.command, example):
                raise ValueError(f"rule {self.rule_id} matches {example!r}, listed as not_match")


@dataclass
class PolicyRuleSet:
    deny: list[PolicyRule] = field(default_factory=list)
    ask: list[PolicyRule] = field(default_factory=list)
    allow: list[PolicyRule] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Check every rule's bucket and that rule ids are unique.

        Run again when an agent is built: rules appended after the rule set
        was created, as the docs show, skipped it, and a deny rule put in the
        allow bucket allowed (the 0.5.0rc3 gate).
        """
        buckets = {
            PolicyEffect.DENY: self.deny,
            PolicyEffect.ASK: self.ask,
            PolicyEffect.ALLOW: self.allow,
        }
        seen: set[str] = set()
        for effect, rules in buckets.items():
            if not isinstance(rules, list):
                raise ValueError(f"{effect.value} rules must be a list")
            normalized: list[PolicyRule] = []
            for rule in rules:
                if isinstance(rule, dict):
                    rule = _rule_from_mapping(rule, effect)
                if not isinstance(rule, PolicyRule):
                    raise ValueError(f"{effect.value} rules must contain PolicyRule values")
                if rule.effect != effect:
                    raise ValueError(
                        f"Rule '{rule.rule_id}' declares effect '{rule.effect.value}' "
                        f"but is stored in the {effect.value} bucket"
                    )
                if rule.rule_id in seen:
                    raise ValueError(f"Duplicate policy rule_id: {rule.rule_id}")
                seen.add(rule.rule_id)
                normalized.append(rule)
            setattr(self, effect.value, normalized)

    def all_rules(self) -> list[PolicyRule]:
        return [*self.deny, *self.ask, *self.allow]


@dataclass
class PolicyBudget:
    max_requests: int | None = None
    max_cost: float | None = None
    used_requests: int = 0
    used_cost: float = 0.0
    count_failed_attempts: bool = True

    def __post_init__(self) -> None:
        if self.max_requests is not None:
            self.max_requests = _non_negative_int(
                self.max_requests, "max_requests", minimum=0
            )
        if self.max_cost is not None:
            self.max_cost = _finite_non_negative(self.max_cost, "max_cost")
        self.used_requests = _non_negative_int(
            self.used_requests, "used_requests", minimum=0
        )
        self.used_cost = _finite_non_negative(self.used_cost, "used_cost")
        self.count_failed_attempts = _strict_bool(
            self.count_failed_attempts, "count_failed_attempts"
        )


@dataclass
class BudgetLimit:
    """What one meter may reach in one scope, and what happens at the wall.

    ``warn_at`` is the fraction of the limit that records a warning before the
    work stops. ``on_exhausted`` is ``pause`` (wait for a person to top it up,
    like an approval) or ``terminate`` (end the run), for unattended jobs.
    """

    meter: str
    limit: float
    window: str = "total"
    warn_at: float = 0.8
    on_exhausted: str = "pause"

    def __post_init__(self) -> None:
        from omnicoreagent.core.budgets import METERS, WINDOWS

        self.meter = _non_empty_string(self.meter, "meter")
        if self.meter not in METERS:
            raise ValueError(
                f"budget meter must be one of: {', '.join(METERS)}; got {self.meter!r}"
            )
        self.window = _non_empty_string(self.window, "window")
        if self.window not in WINDOWS:
            raise ValueError(
                f"budget window must be one of: {', '.join(WINDOWS)}; got {self.window!r}"
            )
        self.limit = _finite_non_negative(self.limit, "limit")
        if self.limit <= 0:
            raise ValueError("budget limit must be greater than zero")
        self.warn_at = _finite_non_negative(self.warn_at, "warn_at")
        if not 0 < self.warn_at <= 1:
            raise ValueError("budget warn_at must be a fraction above 0 and at most 1")
        if self.on_exhausted not in BUDGET_EXHAUSTED_ACTIONS:
            raise ValueError(
                "budget on_exhausted must be one of: "
                f"{', '.join(sorted(BUDGET_EXHAUSTED_ACTIONS))}; got {self.on_exhausted!r}"
            )


@dataclass
class PolicyBudgets:
    """The budgets of a policy, by scope.

    A request, a session, and an agent are identified by the run itself; an
    application is whatever the deployment calls itself, so its budgets need
    an ``application_id`` and nothing is assumed.
    """

    request: list[BudgetLimit] = field(default_factory=list)
    session: list[BudgetLimit] = field(default_factory=list)
    agent: list[BudgetLimit] = field(default_factory=list)
    application: list[BudgetLimit] = field(default_factory=list)
    application_id: str | None = None

    def __post_init__(self) -> None:
        for scope in BUDGET_SCOPES:
            limits = getattr(self, scope)
            if isinstance(limits, BudgetLimit):
                limits = [limits]
            if not isinstance(limits, (list, tuple)):
                raise ValueError(f"budgets.{scope} must be a list of budget limits")
            read = [
                item if isinstance(item, BudgetLimit) else BudgetLimit(**item)
                for item in limits
            ]
            metered = [item.meter for item in read]
            repeated = {meter for meter in metered if metered.count(meter) > 1}
            if repeated:
                raise ValueError(
                    f"budgets.{scope} sets {', '.join(sorted(repeated))} more than once"
                )
            setattr(self, scope, read)
        if self.application_id is not None:
            self.application_id = _non_empty_string(self.application_id, "application_id")
        if self.application and self.application_id is None:
            raise ValueError(
                "budgets.application_id is required to budget an application: it names "
                "the deployment or tenant the budget belongs to"
            )

    def limits_for(self, scope: str) -> list[BudgetLimit]:
        if scope not in BUDGET_SCOPES:
            raise ValueError(f"budget scope must be one of: {', '.join(BUDGET_SCOPES)}")
        return list(getattr(self, scope))

    def is_empty(self) -> bool:
        return not any(getattr(self, scope) for scope in BUDGET_SCOPES)


@dataclass
class PolicyEnvelope:
    version: str = "1"
    name: str = "default-policy"
    mode: PolicyMode | str = PolicyMode.INTERACTIVE
    rules: PolicyRuleSet | dict[str, Any] = field(default_factory=PolicyRuleSet)
    policy_id: str = field(default_factory=lambda: governance_id("policy"))
    profile: PolicyProfile | str | None = None
    provenance: PolicyProvenance | dict[str, Any] = field(default_factory=PolicyProvenance)
    budget: PolicyBudget | dict[str, Any] | None = None
    budgets: PolicyBudgets | dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    policy_id_supplied: bool = False

    def __post_init__(self) -> None:
        self.version = _non_empty_string(self.version, "version")
        self.name = _non_empty_string(self.name, "name")
        self.mode = PolicyMode(self.mode)
        if self.profile is not None:
            self.profile = PolicyProfile(self.profile)
        if isinstance(self.rules, dict):
            self.rules = _rules_from_mapping(self.rules)
        elif not isinstance(self.rules, PolicyRuleSet):
            raise ValueError("rules must be a PolicyRuleSet or dict")
        if isinstance(self.provenance, dict):
            self.provenance = PolicyProvenance(**self.provenance)
        elif not isinstance(self.provenance, PolicyProvenance):
            raise ValueError("provenance must be a PolicyProvenance or dict")
        if isinstance(self.budget, dict):
            self.budget = PolicyBudget(**self.budget)
        elif self.budget is not None and not isinstance(self.budget, PolicyBudget):
            raise ValueError("budget must be a PolicyBudget or dict")
        if isinstance(self.budgets, dict):
            self.budgets = PolicyBudgets(**self.budgets)
        elif self.budgets is not None and not isinstance(self.budgets, PolicyBudgets):
            raise ValueError("budgets must be a PolicyBudgets or dict")
        if self.budgets is not None and self.budgets.is_empty():
            self.budgets = None
        self._carry_over_the_old_budget()
        self.policy_id = _non_empty_string(self.policy_id, "policy_id")
        self.policy_id_supplied = _strict_bool(
            self.policy_id_supplied, "policy_id_supplied"
        )
        if not isinstance(self.metadata, dict):
            raise ValueError("policy metadata must be a dict")

    def _carry_over_the_old_budget(self) -> None:
        """Express ``policy.budget`` in the shape budgets are enforced in.

        The old field counted authority requests and a cost nothing ever set,
        in one process. Its limits are read as the agent's own budget, so a
        policy written before budgets existed still means what it said. A
        limit written in the new shape wins.
        """
        if self.budget is None:
            return
        # A zero limit is how a subagent policy is narrowed today: it stays on
        # the old field, which refuses the request, rather than becoming a
        # budget that says a run may spend nothing.
        carried = []
        if self.budget.max_requests:
            carried.append(BudgetLimit(meter="tool_calls", limit=self.budget.max_requests))
        if self.budget.max_cost:
            carried.append(
                BudgetLimit(meter="model_cost_usd", limit=self.budget.max_cost)
            )
        if not carried:
            return
        budgets = self.budgets or PolicyBudgets()
        already = {limit.meter for limit in budgets.agent}
        budgets.agent = budgets.agent + [
            limit for limit in carried if limit.meter not in already
        ]
        self.budgets = budgets


@dataclass
class CapabilityDescriptor:
    capability: str
    provider: str
    execution_surface: str
    descriptor_source: DescriptorSource | str = DescriptorSource.APP_CODE
    descriptor_trust: DescriptorTrust | str = DescriptorTrust.TRUSTED
    risk_level: str = "low"
    data_classes: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.capability = _non_empty_string(self.capability, "capability")
        self.provider = _non_empty_string(self.provider, "provider")
        self.execution_surface = _non_empty_string(
            self.execution_surface, "execution_surface"
        )
        self.descriptor_source = DescriptorSource(self.descriptor_source)
        self.descriptor_trust = DescriptorTrust(self.descriptor_trust)
        self.risk_level = _risk_level(self.risk_level, "risk_level")
        self.data_classes = _string_list(self.data_classes, "data_classes")
        if not isinstance(self.metadata, dict):
            raise ValueError("descriptor.metadata must be a dict")


@dataclass
class AuthorityTarget:
    path: str | None = None
    host: str | None = None
    resource: str | None = None
    tool_name: str | None = None
    mcp_server: str | None = None

    def __post_init__(self) -> None:
        for name in ("path", "host", "resource", "tool_name", "mcp_server"):
            value = getattr(self, name)
            if value is not None:
                setattr(self, name, _non_empty_string(value, name))


@dataclass
class AuthorityRequest:
    capability: str
    actor: str = "agent"
    target: AuthorityTarget | dict[str, Any] | None = None
    request_id: str = field(default_factory=lambda: governance_id("authreq"))
    provider: str | None = None
    execution_surface: str | None = None
    risk_level: str = "low"
    data_classes: list[str] = field(default_factory=list)
    method: str | None = None
    host: str | None = None
    mcp_server: str | None = None
    budget_cost: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.capability = _non_empty_string(self.capability, "capability")
        self.actor = _non_empty_string(self.actor, "actor")
        if isinstance(self.target, dict):
            self.target = AuthorityTarget(**self.target)
        elif self.target is not None and not isinstance(self.target, AuthorityTarget):
            raise ValueError("request.target must be an AuthorityTarget or dict")
        self.risk_level = _risk_level(self.risk_level, "risk_level")
        self.data_classes = _string_list(self.data_classes, "data_classes")
        self.budget_cost = _finite_non_negative(self.budget_cost, "budget_cost")
        if not isinstance(self.metadata, dict):
            raise ValueError("request.metadata must be a dict")


@dataclass
class PolicyDecision:
    effect: PolicyEffect | str
    request_id: str
    decision_id: str = field(default_factory=lambda: governance_id("decision"))
    policy_id: str | None = None
    policy_hash: str | None = None
    reason_code: ReasonCode | str = ReasonCode.POLICY_ERROR
    reason: str = ""
    matched_rule_ids: list[str] = field(default_factory=list)
    constraints: PolicyConstraints = field(default_factory=PolicyConstraints)
    approval_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.effect = PolicyEffect(self.effect)
        self.reason_code = ReasonCode(self.reason_code)
        if isinstance(self.constraints, dict):
            self.constraints = PolicyConstraints(**self.constraints)


@dataclass
class ApprovalRequest:
    request_id: str
    decision_id: str
    capability: str
    actor: str
    approval_id: str = field(default_factory=lambda: governance_id("approval"))
    target: AuthorityTarget | dict[str, Any] | None = None
    provider: str | None = None
    execution_surface: str | None = None
    risk_level: str = "low"
    data_classes: list[str] = field(default_factory=list)
    method: str | None = None
    host: str | None = None
    mcp_server: str | None = None
    reason: str = ""
    created_at: datetime = field(default_factory=utc_now)
    expires_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.request_id = _non_empty_string(self.request_id, "request_id")
        self.decision_id = _non_empty_string(self.decision_id, "decision_id")
        self.capability = _non_empty_string(self.capability, "capability")
        self.actor = _non_empty_string(self.actor, "actor")
        self.approval_id = _non_empty_string(self.approval_id, "approval_id")
        if isinstance(self.target, dict):
            self.target = AuthorityTarget(**self.target)
        elif self.target is not None and not isinstance(self.target, AuthorityTarget):
            raise ValueError("approval.target must be an AuthorityTarget or dict")
        self.risk_level = _risk_level(self.risk_level, "risk_level")
        self.data_classes = _string_list(self.data_classes, "data_classes")
        if not isinstance(self.metadata, dict):
            raise ValueError("approval.metadata must be a dict")


@dataclass
class ApprovalResult:
    approved: bool
    approval_id: str
    resolved_by: str
    reason: str | None = None
    resolved_at: datetime = field(default_factory=utc_now)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.approved = _strict_bool(self.approved, "approved")
        self.approval_id = _non_empty_string(self.approval_id, "approval_id")
        self.resolved_by = _non_empty_string(self.resolved_by, "resolved_by")
        if not isinstance(self.resolved_at, datetime):
            raise ValueError("resolved_at must be a datetime")
        if not isinstance(self.metadata, dict):
            raise ValueError("approval result metadata must be a dict")


def to_plain(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if is_dataclass(value):
        return {key: to_plain(item) for key, item in asdict(value).items()}
    if isinstance(value, dict):
        return {str(key): to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_plain(item) for item in value]
    return value


def _rules_from_mapping(data: dict[str, Any]) -> PolicyRuleSet:
    return PolicyRuleSet(
        deny=[_rule_from_mapping(item, PolicyEffect.DENY) for item in data.get("deny", [])],
        ask=[_rule_from_mapping(item, PolicyEffect.ASK) for item in data.get("ask", [])],
        allow=[_rule_from_mapping(item, PolicyEffect.ALLOW) for item in data.get("allow", [])],
    )


def _rule_from_mapping(data: dict[str, Any], expected_effect: PolicyEffect) -> PolicyRule:
    payload = dict(data)
    declared_effect = payload.get("effect")
    if declared_effect is not None and PolicyEffect(declared_effect) != expected_effect:
        raise ValueError(
            f"Rule '{payload.get('rule_id', '<unknown>')}' declares effect "
            f"'{declared_effect}' but is stored in the {expected_effect.value} bucket"
        )
    payload["effect"] = expected_effect
    return PolicyRule(**payload)


def _non_empty_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _strict_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _non_negative_int(value: Any, field_name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    if value < minimum:
        comparator = "positive" if minimum == 1 else "non-negative"
        raise ValueError(f"{field_name} must be {comparator}")
    return value


def _finite_non_negative(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{field_name} must be a finite non-negative number")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{field_name} must be a finite non-negative number")
    return value


def _string_list(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of non-empty strings")
    return [_non_empty_string(item, f"{field_name}[]") for item in value]


def _risk_level(value: Any, field_name: str) -> str:
    normalized = _non_empty_string(value, field_name).lower()
    if normalized not in RISK_LEVELS:
        allowed = ", ".join(sorted(RISK_LEVELS))
        raise ValueError(f"{field_name} must be one of: {allowed}")
    return normalized


def _risk_levels(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list")
    return [_risk_level(item, f"{field_name}[]") for item in value]

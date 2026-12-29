from __future__ import annotations

import hashlib
import json
from typing import Any

from omnicoreagent.governance.models import PolicyEnvelope, to_plain


def arguments_digest(arguments: Any) -> str:
    """A digest of tool arguments, for binding approvals without storing them."""
    canonical = json.dumps(arguments, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def canonical_policy_payload(policy: PolicyEnvelope) -> dict[str, Any]:
    payload = to_plain(policy)
    payload.pop("policy_id_supplied", None)
    if not policy.policy_id_supplied:
        payload.pop("policy_id", None)
    provenance = payload.get("provenance") or {}
    for key in ("loaded_at", "policy_hash"):
        provenance.pop(key, None)
    if not provenance.get("source_ref"):
        provenance.pop("source_ref", None)
    if not provenance.get("created_by"):
        provenance.pop("created_by", None)
    if not provenance.get("parent_policy_id"):
        provenance.pop("parent_policy_id", None)
    payload["provenance"] = provenance
    # Budget counters are mutable execution state, not authority.  Keeping
    # them out of the hash lets a policy snapshot survive authorized requests
    # and restart restoration without changing the policy identity.
    budget = payload.get("budget")
    if budget is not None:
        budget.pop("used_requests", None)
        budget.pop("used_cost", None)
    payload = _normalize(payload)
    for effect, rules in (payload.get("rules") or {}).items():
        payload["rules"][effect] = [rule for rule in rules if not _came_with_goals(rule)]
    return _normalize(payload)


def _came_with_goals(rule: dict[str, Any]) -> bool:
    """Whether a rule only says what a built-in profile says of the goal tools.

    A saved task or run goes on only under the policy it was made under, which
    is told by this hash. These rules decide nothing that existed on 0.8.2, so
    they are left out: with them, upgrading paused every saved schedule of a
    default OmniServe app and failed its queued runs (the 2026-12-29 review).
    A rule that says anything else about goals counts, as every rule does."""
    from omnicoreagent.governance.defaults import RULES_FOR_GOALS

    return any(rule == _normalize(to_plain(known)) for known in RULES_FOR_GOALS)


def policy_hash(policy: PolicyEnvelope) -> str:
    canonical = json.dumps(
        canonical_policy_payload(policy),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def attach_policy_hash(policy: PolicyEnvelope) -> PolicyEnvelope:
    policy.provenance.policy_hash = policy_hash(policy)
    return policy


def _normalize(value: Any) -> Any:
    if isinstance(value, dict):
        normalized = {}
        for key, item in value.items():
            item = _normalize(item)
            if item is None:
                continue
            if item == [] or item == {}:
                continue
            normalized[key] = item
        return normalized
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    return value

"""An app that upgrades keeps its schedules, runs and task metadata.

Two reviews of this release (2026-12-29) opened databases made by 0.8.2. A
default OmniServe app had every saved schedule paused when it came due, and a
queued run failed: the built-in policy profiles had gained the rules for goals,
so their hash was another one than the hash saved with the task. A task whose
own metadata held a `goal_id` was cancelled, because the runtime used that name.
"""

from __future__ import annotations

import pytest

from omnicoreagent.background import BackgroundAgentManager, RunStatus
from omnicoreagent.background.models import BackgroundTaskSpec, OverlapPolicy, TriggerType
from omnicoreagent.background.run_helpers import build_run
from omnicoreagent.governance import GovernanceEngine, build_default_policy
from omnicoreagent.governance.hashing import policy_hash
from omnicoreagent.governance.models import PolicyRule
from omnicoreagent.governance.snapshots import POLICY_SNAPSHOT_METADATA_KEY, policy_snapshot_from_policy
from test_goals import _agent

# What 0.8.2 computed for its profiles, and saved with every task and run.
HASHES_OF_082 = {
    "permissive-dev": "3a160cc8b7f20b94903ad03aff47479d8e2cdfafa7e4beff8a8d5800a14bb074",
    "interactive-dev": "bb81a170ae379df29a222d4a5a566afe11e09dbca052578752e16cfadbb767a2",
    "strict-production": "04d5efb376588d5b5ad0529fed582cfcdeabc2e5f45bf1680f90060df9fb30a3",
}


@pytest.mark.parametrize("profile", HASHES_OF_082)
def test_a_built_in_profile_is_still_the_policy_that_082_saved(profile):
    assert build_default_policy(profile).provenance.policy_hash == HASHES_OF_082[profile]


def test_a_changed_rule_about_goals_is_a_changed_policy():
    policy = build_default_policy("permissive-dev")
    before = policy_hash(policy)
    policy.rules.allow = [rule for rule in policy.rules.allow if rule.rule_id != "allow_goal_creation"]
    policy.rules.deny.append(PolicyRule("no_goals", "deny", "goal.create"))
    assert policy_hash(policy) != before
    policy.rules.deny[-1] = PolicyRule("allow_goal_creation", "deny", "goal.create")
    assert policy_hash(policy) != before


@pytest.mark.asyncio
async def test_a_task_and_a_queued_run_saved_by_082_go_on():
    policy = build_default_policy("interactive-dev")
    policy.rules.ask = [r for r in policy.rules.ask if r.rule_id != "ask_background_execution"]
    policy.rules.allow.append(PolicyRule("allow_background", "allow", "background.*"))
    policy.provenance.policy_hash = policy_hash(policy)
    old = build_default_policy("interactive-dev")
    old.rules.ask, old.rules.allow = policy.rules.ask, [
        rule for rule in policy.rules.allow if not rule.capability.startswith("goal.")
    ]
    old.rules.ask = [rule for rule in old.rules.ask if not rule.capability.startswith("goal.")]
    old.provenance.policy_hash = policy_hash(old)
    saved = {POLICY_SNAPSHOT_METADATA_KEY: policy_snapshot_from_policy(old)}

    manager = BackgroundAgentManager(task_store="in_memory", governance_engine=GovernanceEngine(policy))
    try:
        await manager.register_agent("steward", await _agent("done"))
        task = BackgroundTaskSpec(
            task_id="t", agent_id="steward", query="go", schedule={"type": "manual"}, metadata=saved
        )
        await manager.task_store.save_task(task)
        run = await manager.task_store.create_run_with_overlap_guard(
            build_run(task, TriggerType.MANUAL, "go"), OverlapPolicy.SKIP_IF_RUNNING
        )
        await manager._execute_one()
        run = await manager.get_run(run.run_id)
        assert run.status == RunStatus.COMPLETED, run.error
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_names_in_a_tasks_metadata_belong_to_the_app():
    """A CRM may well keep its own goal_id there."""
    manager = BackgroundAgentManager(task_store="in_memory")
    theirs = {
        "goal_id": "OKR-7",
        "pause_after_failures": "never",
        "remember_between_runs": "yes",
        "failures_count_since": "last week",
    }
    try:
        await manager.register_agent("steward", await _agent("done", None))
        await manager.register_task(
            task_id="t", agent_id="steward", query="go", schedule={"type": "manual"}, metadata=dict(theirs)
        )
        for ends in (RunStatus.COMPLETED, RunStatus.FAILED):
            run = await manager.run_now("t", wait=True)
            assert run.status == ends, run.error
        task = await manager.get_task("t")
        assert {key: task.metadata[key] for key in theirs} == theirs
        assert not (await manager.task_store.get_schedule_state("t")).paused
    finally:
        await manager.shutdown()

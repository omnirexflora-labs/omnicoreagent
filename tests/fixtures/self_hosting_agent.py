"""The agent that ``test_self_hosting_containers.py`` hosts.

It names no memory store, as most examples don't: the setup has to give it one.
"""

import asyncio
import os
import time
from pathlib import Path

from omnicoreagent import OmniCoreAgent, ToolRegistry

tools = ToolRegistry()


@tools.register_tool("charge")
async def charge(order: str, seconds: float = 0) -> dict:
    """Charge an order. It is not idempotent: every call adds a line."""
    with Path("/data/charges.txt").open("a") as charges:
        charges.write(f"{order}\n")
    await asyncio.sleep(seconds)
    return {"charged": order}


@tools.register_tool("refund")
def refund(order: str) -> dict:
    """Refund an order. A person is asked first."""
    with Path("/data/charges.txt").open("a") as charges:
        charges.write(f"refund-{order}\n")
    return {"refunded": order}


@tools.register_tool("hang")
async def hang(seconds: float) -> str:
    """Block the whole server, as a tool that forgot an ``await`` does."""
    time.sleep(seconds)
    return "done"


agent = OmniCoreAgent(
    name="hosted",
    system_instruction="You take payments.",
    model_config={
        "provider": "openai",
        "model": "scripted",
        "base_url": os.environ["TEST_MODEL_URL"],
    },
    local_tools=tools,
    agent_config={
        "run_lease_seconds": 15,
        "governance_config": {
            "enabled": True,
            "policy": {
                "name": "payments",
                "mode": "permissive",
                "rules": {
                    "ask": [
                        {
                            "rule_id": "refunds",
                            "capability": "tool.local.call",
                            "target": {"tool_name": "refund"},
                            "reason": "Refunds need a person.",
                        }
                    ]
                },
            },
        },
    },
)

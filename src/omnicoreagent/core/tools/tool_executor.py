from __future__ import annotations

from omnicoreagent.core.budgets import BudgetExhaustedForRun, RunAwaitingBudget
from typing import Any

from omnicoreagent.core.practice import PracticeOnly, current_practice
from omnicoreagent.core.tools.base_tool_handler import BaseToolHandler
from omnicoreagent.core.tools.mcp_results import (
    is_mcp_call_result,
    normalize_mcp_call_result,
)
from omnicoreagent.governance.errors import GovernanceError

RESULT_ENVELOPE_STATUSES = {"success", "partial", "error"}
RESULT_ENVELOPE_KEYS = {"status", "data", "message", "error", "error_type"}


class ToolExecutor:
    """Execute one validated tool call and normalize its result."""

    def __init__(self, tool_handler: BaseToolHandler):
        self.tool_handler = tool_handler

    async def execute(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
    ) -> dict[str, Any]:
        if current_practice() is not None:
            # GovernedToolRunner answers before this. Whatever comes here some other
            # way is stopped: practice does nothing real.
            raise PracticeOnly(f"{tool_name} can't run in practice")
        try:
            result = await self.tool_handler.call(tool_name, tool_args)
            normalized = self._normalize_result(tool_name, tool_args, result)
        except (BudgetExhaustedForRun, RunAwaitingBudget):
            # A budget spent inside the tool (spawn_subagents charges its
            # workers) stops the run, as one spent before it does; as a tool
            # error the run went on to end "success" (the rc7 gate, B7-6).
            raise
        except Exception as e:
            normalized = {
                "tool_name": tool_name,
                "args": tool_args,
                "status": "error",
                "data": None,
                "message": str(e),
            }
            if isinstance(e, GovernanceError):
                # Authority the tool asked for while it ran (a sandbox
                # command) was refused: recorded as a denial, not a failure.
                normalized["governance_error_code"] = e.code

        return normalized

    def _normalize_result(
        self, tool_name: str, tool_args: dict[str, Any], result: Any
    ) -> dict[str, Any]:
        error_type = None
        if isinstance(result, dict):
            is_result_envelope = self._is_result_envelope(result)
            if not is_result_envelope:
                status = "success"
                data = result
                message = None
            else:
                status = result.get("status", "success")
                data = result.get("data")
                message = result.get("message")
                error_type = result.get("error_type")

                if "error" in result and "status" not in result:
                    status = "error"
                    message = message or result.get("error")

                if status == "error" and not message:
                    message = (
                        result.get("error")
                        or "Tool returned error status without message."
                    )

                if status == "success" and data is None:
                    message = (
                        message
                        or "(Tool executed successfully but returned no data; This likely means the action completed or is async.)"
                    )

        elif is_mcp_call_result(result):
            status, data, message = normalize_mcp_call_result(result)

        else:
            data = result
            status = "success"
            message = None

        normalized = {
            "tool_name": tool_name,
            "args": tool_args,
            "status": status,
            "data": data,
            "message": message,
        }
        if error_type is not None:
            normalized["error_type"] = error_type
        return normalized

    @staticmethod
    def _is_result_envelope(result: dict[str, Any]) -> bool:
        status = result.get("status")
        keys = set(result)

        if isinstance(status, str) and status in RESULT_ENVELOPE_STATUSES:
            return keys.issubset(RESULT_ENVELOPE_KEYS)

        if "status" in result:
            return False

        if "error" in result:
            return keys.issubset({"error", "message"})

        return False

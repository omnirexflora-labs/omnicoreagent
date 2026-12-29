import asyncio
import functools
import inspect
from collections.abc import Callable
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints
from types import UnionType

from omnicoreagent.core.tools.call_start import current_start_box, note_may_have_acted


# Built-in tool families governance classifies by their own capabilities.
INTERNAL_TOOL_PROVIDERS = frozenset({"workspace", "artifact", "skill", "sandbox", "code", "goal"})


def _valid_check(name: str, check: Callable | None, function: Callable) -> Callable | None:
    """A check that asks for an argument its tool does not take would fail only
    after a crash, when it is needed: it is refused when the tool is made."""
    if check is None:
        return None
    if not callable(check):
        raise TypeError(f"check of tool {name!r} must be a function")
    takes = inspect.signature(function).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in takes.values()):
        return check
    unknown = [
        p.name
        for p in inspect.signature(check).parameters.values()
        if p.name not in takes
        and p.default is inspect.Parameter.empty
        and p.kind not in {inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL}
    ]
    if unknown:
        raise ValueError(
            f"check of tool {name!r} asks for {', '.join(unknown)}, which the tool does not take"
        )
    return check


class Tool:
    def __init__(
        self,
        name: str,
        description: str,
        inputSchema: dict[str, Any],
        function: Callable,
        idempotent: bool = False,
        check: Callable | None = None,
    ):
        self.name = name
        self.description = description
        self.inputSchema = inputSchema
        self.function = function
        self.provider = "local"
        # Safe to run again with the same arguments (a recovered run re-runs
        # an interrupted call only when this is true).
        self.idempotent = bool(idempotent)
        # Says whether a call whose outcome was lost took effect
        # (core/tools/uncertain_repeat.py).
        self.check = _valid_check(name, check, function)
        self.internal_provider = False
        self.is_async = asyncio.iscoroutinefunction(function)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.inputSchema,
            "function": self.function,
            "provider": self.provider,
            "internal_provider": self.internal_provider,
        }

    async def execute(self, parameters: dict[str, Any]) -> Any:
        """Execute the tool with extracted parameters"""
        try:
            bound = inspect.signature(self.function).bind(**parameters)
        except TypeError as exc:
            raise ValueError(f"Invalid tool arguments: {exc}") from exc
        bound.apply_defaults()
        try:
            return await self._call(bound)
        except Exception:
            note_may_have_acted()
            raise

    async def _call(self, bound: inspect.BoundArguments) -> Any:
        if self.is_async:
            return await self.function(*bound.args, **bound.kwargs)
        # The thread reports into this call's box when the function really
        # starts, so a call that times out can be told apart: still queued
        # (nothing happened) or running (its effect may land later).
        box = current_start_box()

        @functools.wraps(self.function)
        def in_thread(*args, **kwargs):
            if box is not None:
                box["began"] = True
            return self.function(*args, **kwargs)

        return await asyncio.to_thread(in_thread, *bound.args, **bound.kwargs)

    def __repr__(self):
        return f"<Tool name={self.name} async={self.is_async}>"


class ToolRegistry:
    """Registry for local tools that can be executed by agents."""

    def __init__(self):
        self.tools: dict[str, Tool] = {}
        self._internal_tool_providers: dict[str, str] = {}

    def __str__(self):
        """Return a readable string representation of the ToolRegistry."""
        tool_count = len(self.tools)
        tool_names = list(self.tools.keys())
        return f"ToolRegistry({tool_count} tools: {', '.join(tool_names[:3])}{'...' if tool_count > 3 else ''})"

    def __repr__(self):
        """Return a detailed representation of the ToolRegistry."""
        return self.__str__()

    def register(self, tool: Tool | Any):
        """Register a pre-constructed Tool object or a tool wrapper with get_tool()."""
        if hasattr(tool, "get_tool") and callable(tool.get_tool):
            tool = tool.get_tool()

        if not isinstance(tool, Tool):
            raise TypeError(
                "Expected Tool object or object with get_tool() method, "
                f"got {type(tool)}"
            )

        tool.provider = "local"
        tool.internal_provider = False
        self.tools[tool.name.lower()] = tool
        self._internal_tool_providers.pop(tool.name.lower(), None)

    def copy(self) -> "ToolRegistry":
        """A registry with the same tools (the same objects, so a stateful
        tool keeps its state), to which one agent adds its own."""
        copied = ToolRegistry()
        copied.tools = dict(self.tools)
        copied._internal_tool_providers = dict(self._internal_tool_providers)
        return copied

    def merge(self, other_registry: "ToolRegistry"):
        """Merge tools from another registry into this one."""
        for tool in other_registry.list_tools():
            self.register(tool)

    def register_tool(
        self,
        name: str | None = None,
        inputSchema: dict[str, Any] | None = None,
        description: str = "",
        idempotent: bool = False,
        check: Callable | None = None,
    ):
        """Register a function as a tool.

        ``idempotent=True`` declares that running it again with the same
        arguments has no further effect, so a run recovered after a crash may
        re-run an interrupted call; otherwise the model is told its outcome
        is unknown.

        ``check`` answers for a call whose outcome was lost (the process died,
        or the call was cut off): did it take effect? It takes the call's
        arguments, any or all of them by name, may be async, and returns True
        (it did: the same call is not run again), False (it did not: it may
        run) or None (it cannot tell: a person is asked, as without a check).
        """

        def decorator(func: Callable):
            tool_name = name or func.__name__.lower()

            final_description = description or (
                func.__doc__ or "No description provided."
            )

            final_schema = inputSchema or self._infer_schema(func)

            tool = Tool(
                name=tool_name,
                description=final_description.strip(),
                inputSchema=final_schema,
                function=func,
                idempotent=idempotent,
                check=check,
            )
            self.tools[tool_name.lower()] = tool
            self._internal_tool_providers.pop(tool_name.lower(), None)
            return func

        return decorator

    def get_tool(self, name: str) -> Tool | None:
        return self.tools.get(name.lower())

    def mark_internal_tool_provider(self, name: str, provider: str) -> None:
        tool = self.get_tool(name)
        if tool is None:
            raise ValueError(f"Tool '{name}' not found")
        normalized_provider = provider.strip().lower()
        if normalized_provider not in INTERNAL_TOOL_PROVIDERS:
            raise ValueError(
                "internal tool provider must be one of "
                + ", ".join(repr(p) for p in sorted(INTERNAL_TOOL_PROVIDERS))
            )
        self._internal_tool_providers[name.lower()] = normalized_provider
        tool.provider = normalized_provider
        tool.internal_provider = True

    def get_tool_provider(self, name: str) -> str:
        return self._internal_tool_providers.get(name.lower(), "local")

    def is_idempotent(self, name: str) -> bool:
        tool = self.get_tool(name)
        return bool(getattr(tool, "idempotent", False))

    def list_tools(self) -> list[Tool]:
        return list(self.tools.values())

    def get_available_tools(self) -> list[dict[str, Any]]:
        """Get list of available tools for OmniCoreAgent"""
        tools = []
        for tool in self.list_tools():
            tools.append(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.inputSchema,
                    "type": "local",
                }
            )
        return tools

    async def execute_tool(self, tool_name: str, parameters: dict[str, Any]) -> Any:
        """Execute a tool by name with parameters"""
        tool = self.get_tool(tool_name)
        if not tool:
            raise ValueError(f"Tool '{tool_name}' not found")

        return await tool.execute(parameters)

    def _infer_schema(self, func: Callable) -> dict[str, Any]:
        sig = inspect.signature(func)
        props = {}
        required = []
        try:
            annotations = get_type_hints(func)
        except (NameError, TypeError):
            annotations = {}

        docstring = func.__doc__ or ""
        doc_lines = [line.strip() for line in docstring.split("\n") if ":" in line]

        param_docs = {}
        for line in doc_lines:
            parts = line.split(":", 1)
            if len(parts) == 2:
                param_docs[parts[0].strip()] = parts[1].strip()

        for param_name, param in sig.parameters.items():
            if param_name == "self" or param.kind in {
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            }:
                continue

            param_type = (
                param.annotation
                if param.annotation is not inspect.Parameter.empty
                else str
            )
            schema = self._schema_for_type(annotations.get(param_name, param_type))

            if param_name in param_docs:
                schema["description"] = param_docs[param_name]

            props[param_name] = schema

            if param.default is inspect.Parameter.empty:
                required.append(param_name)

        return {
            "type": "object",
            "properties": props,
            "required": required,
            "additionalProperties": False,
        }

    def _schema_for_type(self, annotation: Any) -> dict[str, Any]:
        origin = get_origin(annotation)
        args = get_args(annotation)
        if annotation is Any:
            return {}
        if annotation is type(None):
            return {"type": "null"}
        if origin in {Union, UnionType}:
            return {"anyOf": [self._schema_for_type(item) for item in args]}
        if origin is Literal:
            return {"enum": list(args)}
        if annotation is list or origin is list:
            return {
                "type": "array",
                "items": self._schema_for_type(args[0]) if args else {},
            }
        if annotation is dict or origin is dict:
            return {
                "type": "object",
                "additionalProperties": self._schema_for_type(args[1])
                if len(args) > 1
                else True,
            }
        return {"type": self._map_type(annotation)}

    def _map_type(self, typ: Any) -> str:
        type_map = {
            int: "integer",
            float: "number",
            str: "string",
            bool: "boolean",
            list: "array",
            dict: "object",
        }
        return type_map.get(typ, "string")

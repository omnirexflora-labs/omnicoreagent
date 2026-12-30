from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any

from omnicoreagent.core.token_usage import Usage


def extract_response_content(
    response: Any,
    *,
    strip: bool = True,
    default: str | None = None,
) -> str:
    """Extract text content from supported LLM response shapes."""
    try:
        turn = normalize_model_turn(response)
    except ValueError:
        if default is not None:
            return default
        raise ValueError(
            f"No valid response content found in LLM response: {type(response)}"
        ) from None
    if turn.tool_calls:
        raise ValueError("Expected a text-only response, received tool calls")
    return turn.text.strip() if strip else turn.text


def extract_response_usage(response: Any) -> Usage | None:
    """Extract token usage from supported LLM response objects."""
    raw_usage = getattr(response, "usage", None)
    if raw_usage is None and isinstance(response, dict):
        raw_usage = response.get("usage")
    if raw_usage is None:
        return None
    if isinstance(raw_usage, Usage):
        return raw_usage

    def get(value: Any, name: str) -> Any:
        if isinstance(value, dict):
            return value.get(name)
        return getattr(value, name, None)

    def get_value(name: str) -> int:
        return int(get(raw_usage, name) or 0)

    details: dict[str, int] = {}
    prompt_details = get(raw_usage, "prompt_tokens_details")
    cached = get(prompt_details, "cached_tokens") or get(raw_usage, "cache_read_input_tokens")
    cache_write = (
        get(raw_usage, "cache_creation_input_tokens")
        or get(prompt_details, "cache_creation_tokens")
        or get(prompt_details, "cache_write_tokens")
    )
    reasoning = get(get(raw_usage, "completion_tokens_details"), "reasoning_tokens")
    if cached:
        details["cached_input_tokens"] = int(cached)
    if cache_write:
        details["cache_write_tokens"] = int(cache_write)
    if reasoning:
        details["reasoning_tokens"] = int(reasoning)
    return Usage(
        requests=1,
        request_tokens=get_value("prompt_tokens"),
        response_tokens=get_value("completion_tokens"),
        total_tokens=get_value("total_tokens"),
        details=details,
    )


# Message fields a provider may need back unchanged on the next request:
# reasoning text, Anthropic's signed thinking blocks, OpenAI reasoning items,
# and provider-specific fields (OpenRouter's reasoning details, for example).
CONTINUATION_FIELDS = (
    "reasoning_content",
    "thinking_blocks",
    "reasoning_items",
    "provider_specific_fields",
)


def plain_copy(value: Any) -> Any:
    """A deep, JSON-shaped copy of a LiteLLM value (pydantic or mapping)."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(exclude_none=True)
    if isinstance(value, dict):
        return {key: plain_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain_copy(item) for item in value]
    return deepcopy(value)


def _without_empty(value: Any) -> Any:
    """Drop empty entries of a mapping: LiteLLM attaches placeholders such as
    ``provider_specific_fields={"citations": None}`` to every Anthropic message,
    which are not continuation data."""
    if isinstance(value, dict):
        return {key: item for key, item in value.items() if item not in (None, [], {}, "")}
    return value


def normalize_model_turn(response: Any):
    """Retain the first completion's structured message without interpreting text."""
    from omnicoreagent.core.model_protocol import ModelTurn, ToolRequest

    def get(value, key, default=None):
        return (
            value.get(key, default)
            if isinstance(value, dict)
            else getattr(value, key, default)
        )

    if isinstance(response, ModelTurn):
        return response
    if response is None:
        raise ValueError("Model returned no response")
    if isinstance(response, str):
        return ModelTurn(content=response)

    choices = get(response, "choices")
    if choices is not None:
        if not choices:
            raise ValueError("Model returned no choices")
        choice = choices[0]
        message = get(choice, "message")
        finish_reason = get(choice, "finish_reason")
        token_details = plain_copy(get(choice, "logprobs"))
    else:
        message = get(response, "message", response)
        finish_reason = get(response, "finish_reason")
        token_details = None
    if message is None:
        raise ValueError("Model returned no message")

    content = get(message, "content", get(message, "text"))
    if isinstance(content, list):
        content = [
            block.model_dump() if hasattr(block, "model_dump") else block
            for block in content
        ]
        if not all(isinstance(block, dict) for block in content):
            raise ValueError("Model content blocks must be objects")
    elif content is not None and not isinstance(content, str):
        raise ValueError("Model content must be text or content blocks")

    calls = []
    for call in get(message, "tool_calls", []) or []:
        if get(call, "type", "function") != "function":
            raise ValueError("Unsupported model tool call type")
        function = get(call, "function")
        call_fields = {}
        if get(call, "provider_specific_fields"):
            call_fields["provider_specific_fields"] = plain_copy(get(call, "provider_specific_fields"))
        if get(function, "provider_specific_fields"):
            call_fields["function_provider_specific_fields"] = plain_copy(
                get(function, "provider_specific_fields")
            )
        calls.append(
            ToolRequest(
                id=get(call, "id"),
                name=get(function, "name"),
                arguments=get(function, "arguments"),
                provider_fields=call_fields,
            )
        )
    if len({call.id for call in calls}) != len(calls):
        raise ValueError("Model returned duplicate tool call IDs")
    refusal = get(message, "refusal")
    if content is None and not calls and refusal is None:
        raise ValueError("Model message has neither content nor tool calls")
    return ModelTurn(
        content=content,
        tool_calls=tuple(calls),
        finish_reason=finish_reason,
        usage=extract_response_usage(response),
        refusal=refusal,
        provider_fields={
            key: value
            for key in CONTINUATION_FIELDS
            if (value := _without_empty(plain_copy(get(message, key)))) not in (None, [], {}, "")
        },
        response_metadata={
            **_response_metadata(response, get),
            **({"token_details": token_details} if token_details else {}),
        },
    )


def with_ids_of_its_own(turn: Any) -> Any:
    """The turn, with a new ID for each tool call whose ID this run has used.

    Some model servers number the calls of every answer from ``call_0``. The
    run's record, its approvals and its progress notes tell calls apart by ID,
    so the second ``call_0`` took the place of the first: a payment that had
    gone through was no longer on the record, and a retry made it again (the
    review of 2026-12-30; the same in 0.8.2).
    """
    from omnicoreagent.core.runs import current_run

    run = current_run()
    if run is None or not turn.tool_calls:
        return turn
    used = run.call_ids()
    if used.isdisjoint(call.id for call in turn.tool_calls):
        return turn
    taken = used | {call.id for call in turn.tool_calls}
    calls = []
    for call in turn.tool_calls:
        if call.id in used:
            # A signed ID keeps its signature, which the provider checks.
            name, mark, signature = call.id.partition("__thought__")
            number = 2
            while (new_id := f"{name}_{number}{mark}{signature}") in taken:
                number += 1
            taken.add(new_id)
            call = replace(call, id=new_id)
        calls.append(call)
    return replace(turn, tool_calls=tuple(calls))


def _response_metadata(response: Any, get) -> dict[str, Any]:
    """Provider identity and cost; LiteLLM attaches its computed cost in hidden params."""
    metadata = {
        key: get(response, key)
        # What served the call: its model, the server's fingerprint of the
        # weights and settings, and a version when it reports one. A trainer
        # reusing a run has to know which policy produced it.
        for key in ("id", "model", "system_fingerprint", "model_version", "service_tier")
        if get(response, key) is not None
    }
    hidden = get(response, "_hidden_params") or {}
    cost = hidden.get("response_cost") if isinstance(hidden, dict) else None
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        metadata["cost_usd"] = float(cost)
    return metadata

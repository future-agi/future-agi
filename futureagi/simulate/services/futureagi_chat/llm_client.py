"""LLM client for Future AGI chat service.

Uses the existing LLM class for completion with tools (retry, provider routing, etc.).
"""

from typing import Any, Dict, List, Optional

import litellm
import structlog

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import ModelConfigs
from simulate.services.futureagi_chat.tools import (
    check_for_end_call,
    get_simulator_tools,
)
from simulate.services.types.chat import LLMUsage

# Enable litellm to modify parameters for Bedrock compatibility
litellm.modify_params = True

logger = structlog.get_logger(__name__)


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _read_field(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _extract_cache_usage(usage_obj: Any) -> tuple[int, int]:
    """Return ``(cached_tokens, cache_creation_tokens)`` from a completion usage payload."""
    prompt_details = _read_field(usage_obj, "prompt_tokens_details")
    cached = _non_negative_int(
        _read_field(prompt_details, "cached_tokens")
    ) or _non_negative_int(_read_field(usage_obj, "cache_read_input_tokens"))
    cache_creation = _non_negative_int(
        _read_field(usage_obj, "cache_creation_input_tokens")
    ) or _non_negative_int(_read_field(prompt_details, "cache_creation_tokens"))
    return cached, cache_creation


def generate_simulator_response(
    messages: List[Dict[str, Any]],
    system_prompt: str,
    model: str,
    temperature: float,
    max_tokens: int,
    organization_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Generate a response from the simulator LLM using the LLM class.

    Args:
        messages: Conversation history in OpenAI format.
        system_prompt: System prompt for the simulator.
        model: LLM model to use.
        temperature: Sampling temperature.
        max_tokens: Maximum output tokens.
        organization_id: Organization ID (for logging only).
        workspace_id: Workspace ID (for logging only).

    Returns:
        Dict containing content, tool_calls, has_chat_ended, usage (LLMUsage), model.
    """
    # The session transcript is stored from the agent-under-test's perspective:
    # the persona's lines are "user" and the agent's are "assistant". The
    # persona LLM must speak as the customer, so flip the seating before the
    # call — its own past lines become "assistant" (the side it generates) and
    # the agent's become "user" (the side it replies to). Without the flip the
    # context ends on an assistant turn and the model continues the agent's
    # message instead of answering it; on Vertex/Gemini a trailing "model"
    # turn is literally treated as a continuation, yielding empty or echoed
    # customer messages. Any role other than user/assistant passes through.
    flipped_messages = [
        {
            **m,
            "role": {"user": "assistant", "assistant": "user"}.get(
                m.get("role"), m.get("role")
            ),
        }
        for m in messages
    ]

    # Use content block format with cache_control so Anthropic/Bedrock can
    # cache the system prompt across turns (avoids re-processing each call).
    full_messages = [
        {
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    ] + flipped_messages

    provider = ModelConfigs.get_provider(model)
    llm = LLM(
        provider=provider,
        model_name=model,
        temperature=temperature,
        max_tokens=max_tokens,
    )

    logger.debug(
        "simulator_llm_call",
        model=model,
        provider=provider,
        message_count=len(messages),
        organization_id=organization_id,
    )

    response = llm._get_completion_with_tools(
        full_messages,
        get_simulator_tools(),
    )

    choice = response.choices[0]
    message = choice.message

    content = message.content or ""
    tool_calls = []
    has_chat_ended = False
    ended_reason = None

    if message.tool_calls:
        tool_calls = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            }
            for tc in message.tool_calls
        ]
        has_chat_ended, ended_reason = check_for_end_call(tool_calls)

    usage = LLMUsage()
    if response.usage:
        cached_tokens, cache_creation_tokens = _extract_cache_usage(response.usage)
        usage = LLMUsage(
            input_tokens=_non_negative_int(
                _read_field(response.usage, "prompt_tokens")
            ),
            output_tokens=_non_negative_int(
                _read_field(response.usage, "completion_tokens")
            ),
            total_tokens=_non_negative_int(_read_field(response.usage, "total_tokens")),
            cached_tokens=cached_tokens,
            cache_creation_tokens=cache_creation_tokens,
        )

    logger.debug(
        "simulator_llm_response",
        model=model,
        content_length=len(content),
        tool_calls_count=len(tool_calls),
        has_chat_ended=has_chat_ended,
        cached_tokens=usage.cached_tokens,
        cache_creation_tokens=usage.cache_creation_tokens,
    )

    return {
        "content": content,
        "tool_calls": tool_calls,
        "has_chat_ended": has_chat_ended,
        "ended_reason": ended_reason,
        "usage": usage,
        "model": response.model,
    }

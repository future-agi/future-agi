"""Request rules for Gemini 4 models on direct LiteLLM calls.

LiteLLM recognises "Gemini 3 or newer" only by the substring ``gemini-3``, so it
handles ``gemini-4-*`` ids like Gemini 2.x. It would turn ``reasoning_effort``
and Anthropic-style ``thinking`` into a ``thinkingBudget``, forward penalties
and ``n``, and, while the id is missing from its price map, fold system
messages into user turns and record no cost. Gemini 4 rejects a thinking
budget, ``MINIMAL``, penalties, ``candidateCount > 1``, explicit cached content
and a history that ends on a model turn with HTTP 400.

``apply_gemini4_policy`` rewrites the outgoing LiteLLM kwargs only for the
Gemini 4 models registered here (``LITELLM_MODEL_INFO``) and returns every
other request unchanged, including other ``gemini-4-*`` ids that customers can
already pick, such as ``gemini-4-argon``. The thinking level is
sent as the provider kwarg ``thinkingConfig``, which LiteLLM copies verbatim
into ``generationConfig``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

import litellm

from agentic_eval.core.utils.model_config import ModelConfigs

# Vertex GenerateContent documents uppercase levels (LOW, MEDIUM, HIGH); the
# Interactions API documents lowercase. Until a live call settles it, this is
# the one place to change the casing sent through LiteLLM. The AgentCC gateway
# route is separate: it receives reasoning_effort and sends lowercase.
THINKING_LEVEL_UPPERCASE: Final = True
DEFAULT_THINKING_LEVEL: Final = "MEDIUM"
# A thinking budget at or below this maps to LOW; a larger one to MEDIUM.
LOW_THINKING_BUDGET_MAX: Final = 1024
# Maximum synchronous output. It covers thinking and the answer together.
MAX_OUTPUT_TOKENS: Final = 65_536
# Output cap for short classification calls that ask for LOW thinking.
LOW_THINKING_MIN_OUTPUT_TOKENS: Final = 2048

_LEVELS: Final = ("LOW", "MEDIUM", "HIGH")
_EFFORT_LEVELS: Final = {
    "minimal": "LOW",
    "none": "LOW",
    "disable": "LOW",
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
}
_GEMINI4_ID: Final = re.compile(r"^(?:vertex_ai/|gemini/)?gemini-4-[^/]+$")
_REJECTED_KEYS: Final = (
    "frequency_penalty",
    "presence_penalty",
    "top_k",
    "cached_content",
    "cachedContent",
)
_OUTPUT_CAPS: Final = ("max_tokens", "max_output_tokens", "max_completion_tokens")
_MODEL_ROLES: Final = ("assistant", "model")

# LiteLLM's bundled and remote maps do not list Gemini 4 yet. Without an
# entry, capability lookups return False (system messages are folded into
# user turns) and response_cost is None. Prices: Google, read 7 Dec 2026,
# global endpoint; output includes thinking.
LITELLM_MODEL_INFO: Final[Mapping[str, Mapping[str, Any]]] = {
    "vertex_ai/gemini-4-hydrogen": {
        "litellm_provider": "vertex_ai",
        "mode": "chat",
        "max_input_tokens": 1_048_576,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "input_cost_per_token": 1.5e-06,
        "output_cost_per_token": 7.5e-06,
        "output_cost_per_reasoning_token": 7.5e-06,
        "cache_read_input_token_cost": 7.5e-08,
        "supports_system_messages": True,
        "supports_function_calling": True,
        "supports_response_schema": True,
        "supports_vision": True,
        "supports_audio_input": True,
        "supports_pdf_input": True,
        "supports_reasoning": True,
    },
}


class Gemini4RequestError(ValueError):
    """A request Gemini 4 would reject. Retrying or falling back cannot fix it."""


# The registered models' bare ids. Any other gemini-4-* id is sent exactly as
# before this policy existed.
_POLICY_MODELS: Final = frozenset(key.rsplit("/", 1)[-1] for key in LITELLM_MODEL_INFO)


def is_gemini4(model: object) -> bool:
    """True for a registered Gemini 4 model: its vertex_ai/, gemini/ or bare id."""
    if not isinstance(model, str):
        return False
    normalized = model.strip().lower()
    return (
        _GEMINI4_ID.match(normalized) is not None
        and normalized.rsplit("/", 1)[-1] in _POLICY_MODELS
    )


class _Registration:
    # The model_cost object the entries were last written into. LiteLLM
    # replaces the whole dict when it reloads the map.
    model_cost_id: int | None = None


def register_litellm_models() -> None:
    """Register Gemini 4 with LiteLLM. Safe to call repeatedly.

    Runs after ``import litellm`` has loaded the bundled or remote price map,
    and again whenever that map object has been replaced.
    ``litellm.register_model`` also records the entries so LiteLLM re-applies
    them when it reloads the map.
    """
    if _Registration.model_cost_id == id(litellm.model_cost):
        return
    litellm.register_model(
        {key: dict(info) for key, info in LITELLM_MODEL_INFO.items()}
    )
    _Registration.model_cost_id = id(litellm.model_cost)


def classification_max_tokens(model: str, max_tokens: int) -> int:
    """Output cap for a short classification call that asks for LOW thinking.

    Gemini 4 counts thinking against the output cap, so a 100-400 token cap
    could be spent before the answer starts. Other models keep their cap.
    """
    if is_gemini4(model):
        return max(max_tokens, LOW_THINKING_MIN_OUTPUT_TOKENS)
    return max_tokens


def wire_thinking_level(level: str) -> str:
    return level.upper() if THINKING_LEVEL_UPPERCASE else level.lower()


def gateway_reasoning_effort(
    payload: Mapping[str, Any], *, thinking_level: object = None
) -> str | None:
    """The level to forward to the AgentCC gateway as ``reasoning_effort``.

    The gateway maps reasoning_effort to thinkingLevel. Returns None for models
    that are not Gemini 4, so no level is added to other traffic.
    """
    if not is_gemini4(payload.get("model")):
        return None
    config = payload.get("thinkingConfig")
    level = config.get("thinkingLevel") if isinstance(config, Mapping) else None
    if not isinstance(level, str):
        level = _default_level(payload["model"], thinking_level)
    return _level(level).lower()


def apply_gemini4_policy(
    kwargs: dict[str, Any], *, thinking_level: object = None
) -> dict[str, Any]:
    """Return LiteLLM kwargs that Gemini 4 accepts; other models are untouched.

    ``thinking_level`` is a per-call or per-site level (LOW, MEDIUM or HIGH).
    An explicit ``reasoning_effort``, ``thinking`` or ``thinkingConfig`` in
    the kwargs wins over it; without either the model config's default
    (MEDIUM) applies. Raises ``Gemini4RequestError`` for ``n > 1`` and for a
    history whose last non-system turn is the model's. The input dict and its
    messages are not modified.
    """
    model = kwargs.get("model")
    if not isinstance(model, str) or not is_gemini4(model):
        return kwargs
    register_litellm_models()
    request = dict(kwargs)
    if "/" not in model and not (
        request.get("custom_llm_provider") or request.get("api_key")
    ):
        # LiteLLM cannot infer a provider for a bare Gemini 4 id (it can for
        # bare Gemini 3 ids, which its map lists). The platform config says
        # where the model is served, as it does for the other bare ids. A
        # pinned provider or a caller's own key keeps the id as it is: that
        # call goes where the key was saved for, never to Vertex AI.
        config = ModelConfigs.get_config(model)
        if config is not None and config.model_name.endswith(f"/{model}"):
            request["model"] = config.model_name
    level = _requested_level(request) or _default_level(model, thinking_level)
    request["thinkingConfig"] = {"thinkingLevel": wire_thinking_level(level)}

    for key in _REJECTED_KEYS:
        request.pop(key, None)
    n = request.pop("n", None)
    if n is not None and n != 1:
        raise Gemini4RequestError("Gemini 4 returns one candidate; n must be 1")
    for key in _OUTPUT_CAPS:
        value = request.get(key)
        if isinstance(value, int) and value > MAX_OUTPUT_TOKENS:
            request[key] = MAX_OUTPUT_TOKENS

    messages = request.get("messages")
    if isinstance(messages, list):
        request["messages"] = [_without_cache_control(m) for m in messages]
        _require_open_turn(request["messages"])
    return request


def _requested_level(request: dict[str, Any]) -> str | None:
    effort = request.pop("reasoning_effort", None)
    thinking = request.pop("thinking", None)
    config = request.pop("thinkingConfig", None)
    snake_config = request.pop("thinking_config", None)
    if effort is not None:
        level = _EFFORT_LEVELS.get(str(effort).strip().lower())
        if level is None:
            raise Gemini4RequestError(
                f"reasoning_effort {effort!r} is not supported by Gemini 4; "
                "use low, medium or high"
            )
        return level
    if isinstance(thinking, Mapping):
        if thinking.get("type") == "disabled":
            # Gemini 4 cannot turn thinking off and rejects MINIMAL.
            return "LOW"
        level = _level_for_budget(thinking.get("budget_tokens"))
        if level:
            return level
    for value in (config, snake_config):
        if not isinstance(value, Mapping):
            continue
        explicit = value.get("thinkingLevel") or value.get("thinking_level")
        if isinstance(explicit, str):
            return _level(explicit)
        level = _level_for_budget(
            value.get("thinkingBudget", value.get("thinking_budget"))
        )
        if level:
            return level
    return None


def _level_for_budget(budget: object) -> str | None:
    if isinstance(budget, bool) or not isinstance(budget, int):
        return None
    return "LOW" if budget <= LOW_THINKING_BUDGET_MAX else "MEDIUM"


def _default_level(model: str, thinking_level: object) -> str:
    if isinstance(thinking_level, str):
        return _level(thinking_level)
    config = ModelConfigs.get_config(model)
    configured = config.thinking_level if config else None
    return _level(configured or DEFAULT_THINKING_LEVEL)


def _level(value: str) -> str:
    level = value.strip().upper()
    if level == "MINIMAL":
        return "LOW"
    if level not in _LEVELS:
        raise Gemini4RequestError(
            f"thinking level {value!r} is not supported by Gemini 4; "
            "use LOW, MEDIUM or HIGH"
        )
    return level


def _without_cache_control(message: Any) -> Any:
    # LiteLLM turns cache_control blocks into an explicit cachedContents
    # reference, which Gemini 4 rejects.
    if not isinstance(message, dict):
        return message
    cleaned = {key: value for key, value in message.items() if key != "cache_control"}
    content = cleaned.get("content")
    if isinstance(content, list):
        cleaned["content"] = [
            (
                {key: value for key, value in block.items() if key != "cache_control"}
                if isinstance(block, dict)
                else block
            )
            for block in content
        ]
    return cleaned


def _require_open_turn(messages: list[Any]) -> None:
    for message in reversed(messages):
        role = message.get("role") if isinstance(message, dict) else None
        if role in ("system", "developer"):
            continue
        if role in _MODEL_ROLES:
            raise Gemini4RequestError(
                "Gemini 4 rejects a history that ends on a model turn (a "
                "prefill or an unanswered assistant message); end it on a "
                "user or tool turn"
            )
        return

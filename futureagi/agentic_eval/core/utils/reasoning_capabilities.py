"""Canonical reasoning_effort validation and per-model capability metadata.

Mirrors the cross-provider reasoning rules in ``agentcc-gateway``:
- Claude: ``agentcc-gateway/internal/models/claude_effort.go``
- Gemini / Vertex: ``agentcc-gateway/internal/providers/gemini/thinking_level.go``
- Groq / Qwen3 / GPT-OSS / DeepSeek: ``agentcc-gateway/internal/providers/openai/groq_thinking.go``
- Mistral: ``agentcc-gateway/internal/providers/openai/mistral_reasoning.go``
- OpenAI o-series / GPT-5 / GPT-6: ``agentcc-gateway/internal/modeldb/litellm.json``
  and ``agentcc-gateway/internal/providers/openai/tool_routes.go``
"""

from __future__ import annotations

import math
import re
from typing import Any, Literal

from agentic_eval.core.utils.model_config import ModelConfigs

ReasoningEffortLevel = Literal[
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
]
OpenAIToolRoute = Literal[
    "tools_on_chat",
    "tools_without_effort",
    "tools_only_with_none",
    "tools_on_responses",
    "not_on_chat",
]

REASONING_EFFORT_LEVELS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
REASONING_EFFORT_SET: frozenset[str] = frozenset(REASONING_EFFORT_LEVELS)
_CANONICAL_REASONING_EFFORTS: dict[str, ReasoningEffortLevel] = {
    "none": "none",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}

JUDGE_MODEL_PARAM_KEYS: tuple[str, ...] = (
    "temperature",
    "max_tokens",
    "reasoning_effort",
)
JUDGE_TEMPERATURE_RANGE: tuple[float, float] = (0.0, 2.0)
JUDGE_MAX_TOKENS_RANGE: tuple[int, int] = (1, 65536)

# Exact port of agentcc-gateway/internal/providers/gemini/thinking_level.go.
# Order matters: more specific prefixes appear before shorter ones.
_GEMINI_THINKING_LEVELS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("gemini-4-carbon", ("low", "medium", "high")),
    ("gemini-4-argon", ("low", "medium", "high")),
    ("gemini-4-neon", ("low", "medium", "high", "xhigh")),
    ("gemini-4-hydrogen", ("low", "medium", "high", "xhigh")),
    ("gemini-helium", ("minimal", "low", "medium", "high", "xhigh")),
    ("gemini-3.8-flash", ("low", "medium", "high")),
    ("gemini-3.7-flash", ("low", "medium", "high")),
    ("gemini-3.6-flash", ("minimal", "low", "medium", "high")),
    ("gemini-3.5-flash-lite", ("minimal", "low", "medium", "high")),
    ("gemini-3.5-flash", ("minimal", "low", "medium", "high")),
    ("gemini-3.1-pro", ("low", "medium", "high")),
    ("gemini-3.1-flash-lite", ("minimal", "low", "medium", "high")),
    ("gemini-3-flash", ("minimal", "low", "medium", "high")),
    ("gemini-3-pro", ("low", "high")),
    ("gemini-2.5-pro", ("low", "medium", "high")),
    ("gemini-2.5-flash-lite", ("none", "minimal", "low", "medium", "high")),
    ("gemini-2.5-flash", ("none", "minimal", "low", "medium", "high")),
)

# Exact port of agentcc-gateway/internal/providers/openai/mistral_reasoning.go.
_MISTRAL_WITHOUT_REASONING = re.compile(
    r"(?i)(codestral|devstral|ministral|pixtral|voxtral)"
    r"|^open-"
    r"|^mistral-(tiny|nemo|saba|embed|7b)"
    r"|^mixtral"
    r"|^mistral-(small|medium|large)-(2[0-5]\d\d|3-[0-2](-2[0-5]\d\d)?)$"
    r"|^mistral-large-3$"
)
_MISTRAL_WITH_REASONING = re.compile(
    r"(?i)^(magistral"
    r"|mistral-small-(4|2[6-9]\d\d)"
    r"|mistral-medium-(3[.-]5|[4-9])"
    r"|mistral-large-([4-9]|2[6-9]\d\d)"
    r"|mistral-[5-9])"
)

_CLAUDE_SPLIT = re.compile(r"[-./:@]+")
_NON_CHAT_MODALITY_RE = re.compile(
    r"(^|/|-)(whisper|tts|transcribe|embed|embedding|rerank|dall-e|imagen|"
    r"imagegeneration|moderation|guard|scribe|aura|voxtral|pixtral)(-|$|/|\d)"
    r"|(-image|-tts|-audio|-realtime|nano-banana|search-api)(-[0-9]+|$)",
    re.IGNORECASE,
)
_OPENAI_O_SERIES_RE = re.compile(r"^(o1|o3|o4)(-(mini|pro))?(-\d{4}-\d{2}-\d{2})?$")
_OPENAI_GPT5_RE = re.compile(r"^gpt-5(?:\.(\d+))?(?:-(.+))?$")
_OPENAI_GPT6_RE = re.compile(r"^gpt-6(?:\.(\d+))?(?:-(.+))?$")
_PRO_SUFFIX_RE = re.compile(r"(?:^|-)pro(?:-|$)")
_GROK_4_STD_RE = re.compile(r"^grok-4\.[3-6](?:[-.]|$)")
_GROK_4_XHIGH_RE = re.compile(r"^grok-4\.[7-9](?:[-.]|$)")

_NON_CHAT_MODES = frozenset(
    {
        "embedding",
        "image_generation",
        "audio_transcription",
        "audio_speech",
        "stt",
        "tts",
        "audio",
        "rerank",
        "moderation",
        "completion",
    }
)


def parse_reasoning_effort(value: Any) -> ReasoningEffortLevel | None:
    """Return a canonical lowercase reasoning_effort level, or None if invalid/unset.

    Non-raising parser intended for stored runtime configs (e.g. judge bindings)
    so malformed values gracefully fall back to the model default.
    """
    if not isinstance(value, str):
        return None
    return _CANONICAL_REASONING_EFFORTS.get(value.strip().lower())


def validate_reasoning_effort(value: Any) -> ReasoningEffortLevel | None:
    """Strictly validate an API reasoning_effort value.

    Accepts ``None`` (Auto / model default) or one of the canonical levels
    ``none|minimal|low|medium|high|xhigh|max``. Raises ``ValueError`` otherwise.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(
            "reasoning_effort must be a string or null; allowed values: "
            + ", ".join(REASONING_EFFORT_LEVELS)
        )
    canonical = _CANONICAL_REASONING_EFFORTS.get(value.strip().lower())
    if canonical is None:
        raise ValueError(
            f"Invalid reasoning_effort {value!r}; allowed values: "
            + ", ".join(REASONING_EFFORT_LEVELS)
        )
    return canonical


def validate_judge_model_params(raw: Any) -> dict[str, Any] | None:
    """Strictly validate API ``model_params`` for eval templates.

    Accepts ``None`` or a JSON object containing only ``temperature``,
    ``max_tokens``, and/or ``reasoning_effort``. ``None`` values for individual
    keys are dropped (interpreted as unset / Auto). Raises ``ValueError`` on
    unknown keys or invalid types/ranges.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("model_params must be a JSON object.")

    allowed = set(JUDGE_MODEL_PARAM_KEYS)
    unknown = sorted(set(raw.keys()) - allowed)
    if unknown:
        raise ValueError(
            f"Unsupported model_params key(s): {', '.join(unknown)}. "
            f"Allowed keys: {', '.join(JUDGE_MODEL_PARAM_KEYS)}."
        )

    cleaned: dict[str, Any] = {}

    if "temperature" in raw and raw["temperature"] is not None:
        temp = raw["temperature"]
        if (
            isinstance(temp, bool)
            or not isinstance(temp, (int, float))
            or not math.isfinite(temp)
            or not (JUDGE_TEMPERATURE_RANGE[0] <= temp <= JUDGE_TEMPERATURE_RANGE[1])
        ):
            raise ValueError(
                f"model_params.temperature must be a number between "
                f"{JUDGE_TEMPERATURE_RANGE[0]} and {JUDGE_TEMPERATURE_RANGE[1]}."
            )
        cleaned["temperature"] = float(temp)

    if "max_tokens" in raw and raw["max_tokens"] is not None:
        mt = raw["max_tokens"]
        if isinstance(mt, float) and mt.is_integer():
            mt = int(mt)
        if (
            isinstance(mt, bool)
            or not isinstance(mt, int)
            or not (JUDGE_MAX_TOKENS_RANGE[0] <= mt <= JUDGE_MAX_TOKENS_RANGE[1])
        ):
            raise ValueError(
                f"model_params.max_tokens must be an integer between "
                f"{JUDGE_MAX_TOKENS_RANGE[0]} and {JUDGE_MAX_TOKENS_RANGE[1]}."
            )
        cleaned["max_tokens"] = mt

    if "reasoning_effort" in raw and raw["reasoning_effort"] is not None:
        cleaned["reasoning_effort"] = validate_reasoning_effort(raw["reasoning_effort"])

    return cleaned


def _strip_model_prefixes(model_name: str) -> str:
    """Return the bare lowercase model identifier stripped of provider/region prefixes."""
    lower = model_name.strip().lower()
    if "/" in lower:
        lower = lower.rsplit("/", 1)[-1]
    # Bedrock cross-region & vendor prefixes (e.g. us.anthropic.claude-opus-4-6-v1:0)
    for prefix in ("us.", "eu.", "apac.", "global."):
        if lower.startswith(prefix):
            lower = lower[len(prefix) :]
    for vendor_prefix in (
        "anthropic.",
        "mistral.",
        "deepseek.",
        "openai.",
        "google.",
        "meta.",
        "amazon.",
        "cohere.",
        "qwen.",
    ):
        if lower.startswith(vendor_prefix):
            lower = lower[len(vendor_prefix) :]
    return lower


def claude_version(model_name: str) -> tuple[str, int]:
    """Port of ``agentcc-gateway/internal/models/claude_version.go:claudeVersion``."""
    parts = [p for p in _CLAUDE_SPLIT.split(model_name.strip().lower()) if p]
    for i, part in enumerate(parts):
        if part != "claude" or i + 1 == len(parts):
            continue
        family = parts[i + 1]
        version = 0
        if i + 2 < len(parts) and len(parts[i + 2]) <= 2 and parts[i + 2].isdigit():
            major = int(parts[i + 2])
            version = major * 100
            if i + 3 < len(parts) and len(parts[i + 3]) <= 2 and parts[i + 3].isdigit():
                version += int(parts[i + 3])
        return family, version
    return "", 0


def is_claude_model(model_name: str | None) -> bool:
    if not isinstance(model_name, str) or not model_name.strip():
        return False
    family, _ = claude_version(model_name)
    return bool(family)


def _claude_reasoning_levels(model_name: str) -> list[str]:
    """Return supported effort levels for Claude models matching ``claude_effort.go``."""
    family, version = claude_version(model_name)
    has = False
    highest = False
    xhigh = False
    if family == "opus":
        has, highest, xhigh = version >= 405, version >= 406, version >= 407
    elif family == "sonnet":
        has, highest, xhigh = version >= 406, version >= 406, version >= 500
    elif family == "haiku":
        has, highest, xhigh = version >= 505, version >= 505, version >= 505
    elif family in ("fable", "mythos"):
        has, highest, xhigh = True, True, version >= 500

    if not has:
        return []
    levels = ["low", "medium", "high"]
    if xhigh:
        levels.append("xhigh")
    if highest:
        levels.append("max")
    return levels


def claude_effort_for_model(
    model_name: str, reasoning_effort: str | None
) -> str | None:
    """Translate canonical ``reasoning_effort`` to Anthropic ``output_config.effort``.

    Mirrors ``agentcc-gateway/internal/models/claude_effort.go:ClaudeEffort``:
    ``minimal`` maps to ``low``; ``none`` or unsupported levels return ``None``.
    """
    level = parse_reasoning_effort(reasoning_effort)
    if not level or level == "none":
        return None
    levels = _claude_reasoning_levels(model_name)
    if not levels:
        return None
    if level == "minimal":
        return "low"
    if level in levels:
        return level
    return None


def bedrock_claude_effort_for_model(
    model_name: str, reasoning_effort: str | None
) -> str | None:
    """Translate ``reasoning_effort`` for Bedrock Anthropic InvokeModel.

    Mirrors ``agentcc-gateway/internal/models/claude_effort.go:BedrockClaudeEffort``:
    Opus 4.5 on Bedrock requires a beta header, so effort is omitted for it.
    """
    family, version = claude_version(model_name)
    if family == "opus" and version == 405:
        return None
    return claude_effort_for_model(model_name, reasoning_effort)


def _gemini_has_family(base_model: str, family: str) -> bool:
    """Port of ``agentcc-gateway/internal/providers/gemini/thinking_level.go:hasFamily``."""
    if not base_model.startswith(family):
        return False
    version = base_model[len(family) :]
    if version == "":
        return True
    if version.startswith(("-preview", "-latest", "-cyber")):
        return True
    return len(version) > 1 and version[0] == "-" and version[1].isdigit()


def _gemini_reasoning_levels(base_model: str) -> list[str] | None:
    """Return Gemini effort levels, ``[]`` for known non-reasoning Gemini, or None."""
    if not base_model.startswith("gemini"):
        return None
    # Strip trailing Bedrock/Vertex revision tags like "@001" if any
    normalized = base_model.split("@", 1)[0]
    for family, levels in _GEMINI_THINKING_LEVELS:
        if _gemini_has_family(normalized, family):
            return list(levels)
    return []


# Exact port of agentcc-gateway/internal/providers/openai/tool_routes.go.
# Each entry is (family, openai_route, azure_route).
# Order matters: more specific prefixes (-pro, -codex) appear before their family.
_OPENAI_TOOL_ROUTES: tuple[tuple[str, OpenAIToolRoute, OpenAIToolRoute], ...] = (
    ("gpt-5-pro", "not_on_chat", "not_on_chat"),
    ("gpt-5.2-pro", "not_on_chat", "not_on_chat"),
    ("gpt-5.4-pro", "not_on_chat", "not_on_chat"),
    ("gpt-5.5-pro", "not_on_chat", "not_on_chat"),
    ("gpt-5.6-pro", "not_on_chat", "not_on_chat"),
    ("gpt-5.6-sol-pro", "not_on_chat", "not_on_chat"),
    ("gpt-6-sol-pro", "not_on_chat", "not_on_chat"),
    ("gpt-6-luna-pro", "not_on_chat", "not_on_chat"),
    ("gpt-6.1-terra-pro", "not_on_chat", "not_on_chat"),
    ("gpt-5.3-codex", "not_on_chat", "not_on_chat"),
    ("gpt-5-codex", "tools_on_chat", "not_on_chat"),
    ("gpt-5.1-codex", "tools_on_chat", "not_on_chat"),
    ("gpt-5.2-codex", "tools_on_chat", "not_on_chat"),
    ("codex-mini", "tools_on_chat", "not_on_chat"),
    ("o3-pro", "tools_on_chat", "not_on_chat"),
    ("gpt-5.4", "tools_without_effort", "tools_on_chat"),
    ("gpt-5.5", "tools_without_effort", "tools_on_chat"),
    ("gpt-5.6", "tools_only_with_none", "tools_without_effort"),
    ("gpt-6-sol", "tools_only_with_none", "tools_only_with_none"),
    ("gpt-6-luna", "tools_only_with_none", "tools_only_with_none"),
    ("gpt-6-astra", "tools_on_responses", "tools_on_responses"),
    ("gpt-6.1-sol", "tools_on_responses", "tools_on_responses"),
    ("gpt-6.1-terra", "tools_on_responses", "tools_only_with_none"),
    ("gpt-6.2-sol", "tools_on_responses", "tools_on_responses"),
    ("gpt-6.2-astra", "tools_on_responses", "tools_on_responses"),
    ("gpt-6.3-astra", "tools_on_responses", "tools_on_responses"),
    ("gpt-35-turbo", "tools_on_chat", "tools_on_chat"),
)


def _is_gpt5_chat_base(base_model: str) -> bool:
    """Return True for non-reasoning ``gpt-5-chat*`` snapshots (excludes ``gpt-5.1-chat*``+)."""
    return base_model == "gpt-5-chat" or base_model.startswith("gpt-5-chat-")


def is_openai_gpt5_chat_model(model_name: str | None) -> bool:
    """Return True for non-reasoning ``gpt-5-chat*`` models.

    These snapshots reject ``reasoning_effort`` and accept custom ``temperature``,
    but still require ``max_completion_tokens`` instead of ``max_tokens``.
    """
    if not isinstance(model_name, str) or not model_name.strip():
        return False
    return _is_gpt5_chat_base(_strip_model_prefixes(model_name))


def is_openai_reasoning_model(model_name: str | None) -> bool:
    """Return True for OpenAI o-series and GPT-5/GPT-6 reasoning models.

    Note: ``o1-mini`` and ``o1-preview`` are o-series reasoning models for
    ``max_completion_tokens`` / ``temperature`` handling, even though they do
    not accept the ``reasoning_effort`` parameter (handled by
    ``_openai_reasoning_levels`` returning ``[]``). ``gpt-5-chat*`` snapshots
    are excluded as non-reasoning chat models.
    """
    if not isinstance(model_name, str) or not model_name.strip():
        return False
    base = _strip_model_prefixes(model_name)
    if _NON_CHAT_MODALITY_RE.search(base) or _is_gpt5_chat_base(base):
        return False
    if _OPENAI_O_SERIES_RE.match(base):
        return True
    if _OPENAI_GPT5_RE.match(base) or _OPENAI_GPT6_RE.match(base):
        return True
    return False


def _is_pro_suffix(suffix: str) -> bool:
    return bool(_PRO_SUFFIX_RE.search(suffix))


def _is_gpt_pro_model(base_model: str) -> bool:
    """Return True for GPT-5 / GPT-6 ``-pro`` variants (Responses API only)."""
    m5 = _OPENAI_GPT5_RE.match(base_model)
    if m5 and _is_pro_suffix(m5.group(2) or ""):
        return True
    m6 = _OPENAI_GPT6_RE.match(base_model)
    return bool(m6 and _is_pro_suffix(m6.group(2) or ""))


def openai_chat_tool_route(
    model_name: str | None, *, azure: bool = False
) -> OpenAIToolRoute:
    """Return OpenAI or Azure Chat Completions tool-calling compatibility.

    Mirrors ``agentcc-gateway/internal/providers/openai/tool_routes.go``
    (``toolRouteOf`` when ``azure=False`` and ``AzureToolRoute`` when ``azure=True``),
    classifying GPT-5/GPT-6 ``-pro`` variants as ``not_on_chat`` before checking
    non-pro family prefixes so ``"none"`` is never sent to ``-pro`` models.
    """
    if not isinstance(model_name, str) or not model_name.strip():
        return "tools_on_chat"
    base = _strip_model_prefixes(model_name)
    if _is_gpt_pro_model(base):
        return "not_on_chat"
    for family, openai_route, azure_route in _OPENAI_TOOL_ROUTES:
        if base == family or base.startswith(f"{family}-"):
            return azure_route if azure else openai_route
    if not azure and base.startswith("gpt-"):
        version = base[4:]
        digits = re.split(r"[.-]", version, maxsplit=1)[0]
        if digits.isdigit() and int(digits) >= 6:
            return "tools_on_responses"
    return "tools_on_chat"


def _is_non_reasoning_qwen3(base_model: str) -> bool:
    """Return True for non-reasoning Qwen3 variants (e.g. qwen3-coder*, qwen3-*-instruct*)."""
    if "qwen3" not in base_model:
        return False
    if "qwen3-coder" in base_model:
        return True
    return "-instruct" in base_model and "-thinking" not in base_model


def _is_groq_provider(raw_lower: str, provider_lower: str) -> bool:
    return provider_lower == "groq" or raw_lower.startswith("groq/")


def _is_groq_qwen3_binary(raw_lower: str, base_model: str, provider_lower: str) -> bool:
    """Return True for Groq Qwen3 models accepting only ``none``|``default`` (non-qwen3.8-27b)."""
    if not _is_groq_provider(raw_lower, provider_lower):
        return False
    if "qwen3" not in base_model or _is_non_reasoning_qwen3(base_model):
        return False
    return not (base_model == "qwen3.8-27b" or base_model.startswith("qwen3.8-27b-"))


def _openai_reasoning_levels(base_model: str) -> list[str] | None:
    """Return OpenAI effort levels, ``[]`` for known non-reasoning OpenAI, or None."""
    if (
        base_model == "o1-preview"
        or base_model.startswith("o1-preview-")
        or base_model == "o1-mini"
        or base_model.startswith("o1-mini-")
    ):
        return []
    if _OPENAI_O_SERIES_RE.match(base_model):
        return ["low", "medium", "high"]

    if _is_gpt5_chat_base(base_model):
        return []

    m6 = _OPENAI_GPT6_RE.match(base_model)
    if m6:
        minor_str = m6.group(1)
        suffix = m6.group(2) or ""
        # Per litellm.json / catalog flags, only non-pro gpt-6-sol, gpt-6-luna,
        # and gpt-6.1-terra accept reasoning_effort="none". gpt-6-astra,
        # gpt-6-rosalind, gpt-6.1-sol, and all gpt-6.2+/gpt-6.3+ reject "none".
        supports_none = not _is_pro_suffix(suffix) and (
            (
                minor_str is None
                and (
                    suffix == "sol"
                    or suffix.startswith("sol-")
                    or suffix == "luna"
                    or suffix.startswith("luna-")
                )
            )
            or (minor_str == "1" and (suffix == "terra" or suffix.startswith("terra-")))
        )
        if supports_none:
            return ["none", "low", "medium", "high", "xhigh", "max"]
        return ["low", "medium", "high", "xhigh", "max"]

    m5 = _OPENAI_GPT5_RE.match(base_model)
    if m5:
        minor_str = m5.group(1)
        suffix = m5.group(2) or ""
        is_pro = _is_pro_suffix(suffix)
        if minor_str is None:
            if is_pro:
                # gpt-5-pro supports only "high"
                return ["high"]
            # GPT-5 (5.0 family): supports minimal..high
            return ["minimal", "low", "medium", "high"]
        minor = int(minor_str)
        if minor == 1:
            if is_pro:
                return ["medium", "high"]
            if "codex-max" in suffix:
                return ["minimal", "low", "medium", "high", "xhigh"]
            if "codex" in suffix or "chat" in suffix:
                return ["minimal", "low", "medium", "high"]
            return ["none", "low", "medium", "high"]
        if minor >= 6:
            # GPT-5.6+: includes "max"; -pro drops "none"/"low"
            if is_pro:
                return ["medium", "high", "xhigh", "max"]
            return ["none", "low", "medium", "high", "xhigh", "max"]
        # GPT-5.2..5.5: -pro drops "none"/"minimal"/"low" (only medium/high/xhigh)
        if is_pro:
            return ["medium", "high", "xhigh"]
        if minor in (2, 3) and ("codex" in suffix or "chat" in suffix):
            return ["none", "minimal", "low", "medium", "high", "xhigh"]
        return ["none", "low", "medium", "high", "xhigh"]

    if base_model.startswith(("gpt-4", "gpt-3.5", "gpt-3", "chatgpt-")):
        return []
    return None


def _litellm_model_cost_levels(model_name: str, base_model: str) -> list[str]:
    """Quietly read per-level capability flags from ``litellm.model_cost``."""
    try:
        import litellm

        model_cost = getattr(litellm, "model_cost", None)
        if not isinstance(model_cost, dict):
            return []
        info = model_cost.get(model_name) or model_cost.get(base_model)
        if not isinstance(info, dict) or not info.get("supports_reasoning"):
            return []
        levels = ["low", "medium", "high"]
        if info.get("supports_minimal_reasoning_effort") is True:
            levels.insert(0, "minimal")
        if info.get("supports_xhigh_reasoning_effort") is True:
            levels.append("xhigh")
        if info.get("supports_max_reasoning_effort") is True:
            levels.append("max")
        return levels
    except (ImportError, AttributeError, TypeError, KeyError):
        return []


def is_explicitly_non_reasoning_model(
    model_name: str | None,
    *,
    provider: str | None = None,
    mode: str | None = None,
) -> bool:
    """Return True for models explicitly known not to accept reasoning_effort.

    Used by both ``get_model_reasoning_capabilities`` and ``get_llm_parameters``
    to prevent built-in judges, non-chat modalities, and explicit non-reasoning
    models from surfacing a reasoning picker via generic fallbacks.
    """
    if not isinstance(model_name, str) or not model_name.strip():
        return True
    if mode and mode.strip().lower() in _NON_CHAT_MODES:
        return True

    raw = model_name.strip()
    lower = raw.lower()
    provider_lower = (provider or "").strip().lower()
    base = _strip_model_prefixes(raw)

    # Built-in FutureAGI judges & decision models use fixed settings — no thinking picker.
    if (
        ModelConfigs.is_turing(raw)
        or ModelConfigs.is_protect(raw)
        or provider_lower in ("turing", "protect", "protect_flash", "typesafe")
        or lower.startswith(("turing_", "protect", "jev-", "decision/"))
        or base.startswith(("turing_", "protect", "jev-"))
    ):
        return True

    # Non-chat modalities never expose reasoning_effort.
    if _NON_CHAT_MODALITY_RE.search(lower) or _NON_CHAT_MODALITY_RE.search(base):
        return True

    # OpenAI models that reject reasoning_effort.
    if (
        base == "o1-preview"
        or base.startswith("o1-preview-")
        or base == "o1-mini"
        or base.startswith("o1-mini-")
        or _is_gpt5_chat_base(base)
        or base.startswith(("gpt-4", "gpt-3.5", "gpt-3", "chatgpt-"))
    ):
        return True

    # Non-reasoning Qwen3 variants (e.g. qwen3-coder*).
    if _is_non_reasoning_qwen3(base):
        return True

    # Non-reasoning Grok variants.
    if "grok" in base and "non-reasoning" in base:
        return True

    # Non-reasoning Mistral models.
    if _MISTRAL_WITHOUT_REASONING.search(base):
        return True

    return False


def get_model_reasoning_capabilities(
    model_name: str | None,
    provider: str | None = None,
    mode: str | None = None,
) -> tuple[bool, list[str]]:
    """Return ``(supports_reasoning, reasoning_levels)`` for a model.

    Always returns ``(False, [])`` for FutureAGI Turing/Protect/Jev/Decision
    models, non-chat modalities (TTS/STT/image/embeddings), and non-reasoning
    models. Mirrors ``agentcc-gateway`` provider rules for Claude, Gemini,
    OpenAI, Mistral, Groq, and xAI.
    """
    if (
        not isinstance(model_name, str)
        or not model_name.strip()
        or is_explicitly_non_reasoning_model(model_name, provider=provider, mode=mode)
    ):
        return False, []

    raw = model_name.strip()
    lower = raw.lower()
    provider_lower = (provider or "").strip().lower()
    base = _strip_model_prefixes(raw)

    # 1. Claude (Anthropic / Bedrock / Vertex / OpenRouter)
    if "claude" in base:
        levels = _claude_reasoning_levels(raw)
        return (bool(levels), levels)

    # 2. Gemini (Gemini API / Vertex AI / OpenRouter)
    gemini_levels = _gemini_reasoning_levels(base)
    if gemini_levels is not None:
        return (bool(gemini_levels), gemini_levels)

    # 3. OpenAI (OpenAI / Azure / OpenRouter)
    openai_levels = _openai_reasoning_levels(base)
    if openai_levels is not None:
        return (bool(openai_levels), openai_levels)

    # 4. DeepSeek-R1 & QwQ always reason (reasoning_effort stripped on Groq/direct)
    if "deepseek-r1" in base or base.startswith("qwq"):
        return False, []

    # 5. Open-weight reasoning models on Groq / Fireworks / OpenRouter
    if "gpt-oss" in base:
        return True, ["low", "medium", "high"]
    if "qwen3" in base:
        if _is_groq_qwen3_binary(lower, base, provider_lower):
            # Groq Qwen3 (qwen3-32b / qwen3.6-27b) accepts only off/on ("none"/"default");
            # expose canonical levels so API validators stay strict while direct Groq
            # calls map non-"none" levels to "default" (mirroring groq_thinking.go).
            return True, ["none", "medium"]
        return True, ["none", "low", "medium", "high"]

    # 6. Mistral / Magistral
    if provider_lower in (
        "mistral",
        "codestral",
        "text-completion-codestral",
    ) or base.startswith(
        (
            "mistral",
            "magistral",
            "codestral",
            "devstral",
            "ministral",
            "pixtral",
            "voxtral",
            "mixtral",
        )
    ):
        if _MISTRAL_WITH_REASONING.match(base):
            return True, ["none", "low", "medium", "high"]
        return False, []

    # 7. xAI Grok
    if provider_lower == "xai" or base.startswith("grok"):
        if base.startswith("grok-3-mini"):
            return True, ["low", "high"]
        if _GROK_4_XHIGH_RE.match(base):
            return True, ["low", "medium", "high", "xhigh"]
        if _GROK_4_STD_RE.match(base):
            return True, ["low", "medium", "high"]
        return False, []

    # 8. Fallback for other/future models registered in litellm.model_cost
    fallback_levels = _litellm_model_cost_levels(raw, base)
    return (bool(fallback_levels), fallback_levels)


def resolve_reasoning_effort_for_model(
    model_name: str | None,
    reasoning_effort: str | None,
    *,
    provider: str | None = None,
    for_gateway: bool = False,
) -> str | None:
    """Resolve ``reasoning_effort`` safely for direct or gateway provider calls.

    Returns ``None`` when the model does not support ``reasoning_effort`` (e.g.
    ``gpt-4o``, ``o1-mini``, ``o1-preview``, ``turing_*``, ``protect``,
    ``qwen3-coder``) or when the requested effort level is outside the model's
    supported level set (e.g. ``max`` on ``o3``, ``none`` on ``gpt-6-astra``,
    ``low`` on ``gpt-5-pro``), preventing upstream HTTP 400 errors after a model
    switch.

    Provider normalizations:
    - Claude: mirrors ``claude_effort_for_model`` by mapping ``minimal`` to ``low``.
    - Groq Qwen3 (non-``qwen3.8-27b``): mirrors ``groq_thinking.go`` — on direct
      Groq calls (``for_gateway=False``) maps any non-``none`` level to
      ``"default"``; on gateway calls (``for_gateway=True``) forwards the
      canonical level so ``agentcc-gateway`` normalizes it with
      ``reasoning_format="parsed"``.
    """
    level = parse_reasoning_effort(reasoning_effort)
    if (
        not level
        or not isinstance(model_name, str)
        or not model_name.strip()
        or is_explicitly_non_reasoning_model(model_name, provider=provider, mode="chat")
    ):
        return None

    raw = model_name.strip()
    lower = raw.lower()
    provider_lower = (provider or "").strip().lower()
    base = _strip_model_prefixes(raw)

    # Managed gateway alias ("falcon_ai") is mapped server-side by agentcc-gateway
    # to its configured frontier backing model; forward the validated canonical
    # effort so the gateway translates/clamps it per upstream provider while
    # turing_* / protect* / gpt-4o remain blocked by the guard above.
    if for_gateway and lower == "falcon_ai":
        return level

    if _is_groq_qwen3_binary(lower, base, provider_lower):
        if level == "none":
            return "none"
        return level if for_gateway else "default"

    supports_reasoning, levels = get_model_reasoning_capabilities(
        model_name, provider=provider, mode="chat"
    )
    if not supports_reasoning or not levels:
        return None
    if level in levels:
        return level
    if is_claude_model(model_name) and level == "minimal" and "low" in levels:
        return "low"
    return None

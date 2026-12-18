import math
import re
from functools import lru_cache
from typing import Any

from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from tfc.utils.model_price_key import claude_price_key

_MATCH_BOUNDARY_CHARS = {"-", "/", ".", "@", ":"}
# Only genuine snapshot/alias suffixes (date stamps, -latest, or Bedrock -vN:M)
# may inherit pricing from a base model. Cross-version suffixes like ".9"
# (grok-4.9), "-9" (claude-sonnet-5-9), or ".1-flash" (deepseek-v4 -> v4.1-flash)
# MUST NOT inherit another model's price.
_SNAPSHOT_SUFFIX_RE = re.compile(
    r"^(?:"
    r"-latest"
    r"|-\d{4}-\d{2}-\d{2}(?:-[a-z0-9]+)*"
    r"|[-@]\d{8}(?:-[a-z0-9]+)*"
    r"|-\d{2}-\d{4}"
    r"|-\d{4}"
    r"|-\d{8}-v\d+:\d+"
    r"|-v\d+(?::\d+)?"
    r"|@\d{3}"
    r"|-(?:preview(?:-[a-z0-9-]+)?|exp(?:-[a-z0-9-]+)?|beta)"
    r"|:(?:free|beta|exacto|nitro|floor|thinking|extended)"
    r")$"
)
_ROUTER_PROVIDERS = {"openrouter"}
_PROVIDER_PRIORITY = (
    "openai",
    "anthropic",
    "azure",
    "bedrock",
    "gemini",
    "vertex_ai",
    "openrouter",
)


def _normalize_model_name(name: str) -> str:
    return name.strip().lower()


def _extract_provider_hint(model_name_normalized: str) -> str | None:
    if "/" not in model_name_normalized:
        return None
    provider = model_name_normalized.split("/", 1)[0].strip()
    if not provider:
        return None
    # Only return provider hint if it's a known provider
    # This avoids treating size/quality prefixes like "256-x-256" or "standard"
    # as providers
    if provider in _PROVIDER_PRIORITY or provider in _ROUTER_PROVIDERS:
        return provider
    return None


def _aliases(model_name_normalized: str) -> set[str]:
    aliases = {model_name_normalized}
    if model_name_normalized.startswith("openrouter/"):
        upstream = model_name_normalized[len("openrouter/") :].strip()
        if upstream:
            aliases.add(upstream)
    if "/" in model_name_normalized:
        tail = model_name_normalized.rsplit("/", 1)[-1].strip()
        if tail:
            aliases.add(tail)
    return aliases


def _is_boundary_match(prefix: str, full: str) -> bool:
    if not full.startswith(prefix):
        return False
    if len(full) == len(prefix):
        return True
    return full[len(prefix)] in _MATCH_BOUNDARY_CHARS


def _is_snapshot_suffix(suffix: str) -> bool:
    return bool(suffix and _SNAPSHOT_SUFFIX_RE.match(suffix))


def _looks_like_version_suffix(suffix: str) -> bool:
    return _is_snapshot_suffix(suffix)


def _version_sort_key(suffix: str) -> tuple[int, int, str]:
    """
    Returns a comparable key for version-like suffixes.

    Ordering:
    - "latest" wins over numeric versions
    - numeric versions are compared by digit-length, then lexicographically
    - non-numeric tails are last
    """
    tail = suffix[1:] if suffix and suffix[0] in _MATCH_BOUNDARY_CHARS else suffix
    tail = tail.strip()
    if tail.startswith("latest"):
        return (2, 0, tail)

    if tail and tail[0].isdigit():
        i = 0
        while i < len(tail) and (tail[i].isdigit() or tail[i] == "-"):
            i += 1
        leading = tail[:i].strip("-")
        digits = leading.replace("-", "")
        if digits:
            return (1, len(digits), digits)

    if tail.startswith("v") and len(tail) > 1 and tail[1].isdigit():
        j = 1
        while j < len(tail) and tail[j].isdigit():
            j += 1
        digits = tail[1:j]
        if digits:
            return (0, len(digits), digits)

    return (0, 0, tail)


def _pick_best_candidate(
    candidates: list[dict],
    *,
    provider_hint: str | None,
    prefer_unprefixed: bool,
) -> dict | None:
    if not candidates:
        return None

    def provider_priority(provider: str) -> int:
        if provider in _PROVIDER_PRIORITY:
            return _PROVIDER_PRIORITY.index(provider)
        return len(_PROVIDER_PRIORITY)

    def sort_key(model: dict) -> tuple:
        model_name = model.get("model_name")
        model_name_norm = (
            _normalize_model_name(model_name) if isinstance(model_name, str) else ""
        )
        provider = model.get("providers")
        provider_norm = (
            _normalize_model_name(provider) if isinstance(provider, str) else ""
        )

        hint_mismatch = 0
        if provider_hint:
            hint_mismatch = 0 if provider_norm == provider_hint else 1

        is_unprefixed = ("/" not in model_name_norm) and ("." not in model_name_norm)
        unprefixed_mismatch = 0
        if prefer_unprefixed:
            unprefixed_mismatch = 0 if is_unprefixed else 1

        return (
            hint_mismatch,
            unprefixed_mismatch,
            provider_priority(provider_norm),
            len(model_name_norm),
            model_name_norm,
        )

    return sorted(candidates, key=sort_key)[0]


def _find_exact_or_alias_match(
    models: list[dict],
    *,
    requested_norm: str,
    provider_hint: str | None,
) -> dict | None:
    requested_aliases = _aliases(requested_norm)
    requested_key = claude_price_key(requested_norm)
    prefer_unprefixed = (
        provider_hint is None and "/" not in requested_key and "." not in requested_key
    )

    # 1) Exact match
    for model in models:
        available_name = model.get("model_name")
        if not isinstance(available_name, str):
            continue
        if _normalize_model_name(available_name) == requested_norm:
            return model

    # 1b) Same full name with the alternate Claude version spelling.
    for model in models:
        available_name = model.get("model_name")
        if not isinstance(available_name, str):
            continue
        if claude_price_key(_normalize_model_name(available_name)) == requested_key:
            return model

    # 2) Exact match against aliases (handles missing/extra/alternate provider prefixes,
    #    e.g., "openai/tts-1" vs "tts-1", "x-ai/grok-4.7" vs "xai/grok-4.7",
    #    "google/gemini-4-carbon" vs "gemini/gemini-4-carbon", or
    #    "qwen/qwen4-max" vs "openrouter/qwen/qwen4-max").
    alias_candidates: list[dict] = []
    for model in models:
        available_name = model.get("model_name")
        if not isinstance(available_name, str):
            continue
        available_norm = _normalize_model_name(available_name)
        if requested_aliases & _aliases(available_norm):
            alias_candidates.append(model)
    best = _pick_best_candidate(
        alias_candidates,
        provider_hint=provider_hint,
        prefer_unprefixed=prefer_unprefixed,
    )
    if best:
        return best

    # 2b) Provider alias match with the alternate Claude version spelling.
    requested_alias_keys = _aliases(requested_key)
    separator_candidates: list[dict] = []
    for model in models:
        available_name = model.get("model_name")
        if not isinstance(available_name, str):
            continue
        available_key = claude_price_key(_normalize_model_name(available_name))
        if requested_alias_keys & _aliases(available_key):
            separator_candidates.append(model)
    return _pick_best_candidate(
        separator_candidates,
        provider_hint=provider_hint,
        prefer_unprefixed=prefer_unprefixed,
    )


def _find_best_match(
    models: list[dict],
    *,
    requested_norm: str,
    provider_hint: str | None,
) -> dict | None:
    best = _find_exact_or_alias_match(
        models,
        requested_norm=requested_norm,
        provider_hint=provider_hint,
    )
    if best:
        return best

    requested_key = claude_price_key(requested_norm)
    requested_alias_keys = _aliases(requested_key)
    prefer_unprefixed = (
        provider_hint is None and "/" not in requested_key and "." not in requested_key
    )

    # 3) Requested carries a dated/latest snapshot suffix on an exact catalog base
    #    (e.g., "gpt-4o-mini-2024-07-18" -> "gpt-4o-mini", "claude-sonnet-5-5-latest"
    #    -> "claude-sonnet-5-5"). Never cross-match different model versions like
    #    "grok-4.9" -> "grok-4" or "claude-sonnet-5-9" -> "claude-sonnet-5".
    best_prefix_len = -1
    prefix_candidates: list[dict] = []
    for model in models:
        available_name = model.get("model_name")
        if not isinstance(available_name, str):
            continue
        available_key = claude_price_key(_normalize_model_name(available_name))
        for available_variant in _aliases(available_key):
            for requested_variant in requested_alias_keys:
                if (
                    requested_variant != available_variant
                    and requested_variant.startswith(available_variant)
                ):
                    suffix = requested_variant[len(available_variant) :]
                    if not _is_snapshot_suffix(suffix):
                        continue
                    match_len = len(available_variant)
                    if match_len > best_prefix_len:
                        best_prefix_len = match_len
                        prefix_candidates = [model]
                    elif match_len == best_prefix_len:
                        prefix_candidates.append(model)

    best = _pick_best_candidate(
        prefix_candidates,
        provider_hint=provider_hint,
        prefer_unprefixed=prefer_unprefixed,
    )
    if best:
        return best

    # 4) Available is more specific than requested (prefer version-like expansions only)
    version_candidates: list[tuple[tuple[int, int, str], dict]] = []
    for model in models:
        available_name = model.get("model_name")
        if not isinstance(available_name, str):
            continue
        available_key = claude_price_key(_normalize_model_name(available_name))
        for available_variant in _aliases(available_key):
            for requested_variant in requested_alias_keys:
                if requested_variant == available_variant:
                    continue
                if not _is_boundary_match(requested_variant, available_variant):
                    continue
                suffix = available_variant[len(requested_variant) :]
                if _looks_like_version_suffix(suffix):
                    version_candidates.append((_version_sort_key(suffix), model))

    if version_candidates:
        best_key = max(key for key, _ in version_candidates)
        best_models = [model for key, model in version_candidates if key == best_key]
        return _pick_best_candidate(
            best_models,
            provider_hint=provider_hint,
            prefer_unprefixed=prefer_unprefixed,
        )

    return None


@lru_cache(maxsize=512)
def get_model_info(model_name: str) -> dict | None:
    """
    Get full model configuration by model name with fuzzy matching support.

    Matching strategy (in order):
    1. Exact match, then the same with the Claude version separator normalized
       (e.g., "claude-sonnet-5.5" matches "claude-sonnet-5-5")
    2. Alias match (handles provider prefixes like "openai/tts-1" vs "tts-1"),
       then the same with the Claude version separator normalized
    3. Longest prefix match with boundary checks for versioned names
       (e.g., "gpt-5-nano-2025-08-07" matches "gpt-5-nano")
    4. Version-like expansion for unversioned names
       (e.g., "claude-3-haiku" can match "claude-3-haiku-20240307")

    Args:
        model_name: The model identifier (e.g., "gpt-4o", "gpt-5-nano-2025-08-07")

    Returns:
        Full model configuration dict or None if not found
    """
    return _resolve_model_info(model_name, AVAILABLE_MODELS)


def _resolve_model_info(model_name: str, models: list[Any]) -> dict | None:
    requested_norm = _normalize_model_name(model_name)
    if not requested_norm:
        return None

    provider_hint = _extract_provider_hint(requested_norm)
    if provider_hint:
        provider_models = [
            m
            for m in models
            if isinstance(m.get("providers"), str)
            and _normalize_model_name(m["providers"]) == provider_hint
        ]
        result = _find_best_match(
            provider_models, requested_norm=requested_norm, provider_hint=provider_hint
        )
        if result:
            return result
        # Fallback: try searching all models with the model name after stripping
        # the provider prefix (e.g., "openai/dall-e-3" -> search for "dall-e-3")
        stripped_name = (
            requested_norm.split("/", 1)[-1]
            if "/" in requested_norm
            else requested_norm
        )
        if stripped_name != requested_norm:
            result = _find_best_match(
                models,
                requested_norm=stripped_name,
                provider_hint=provider_hint,
            )
            if result:
                return result

    # If no provider is explicitly requested, prefer exact/alias matches across all
    # providers (direct providers still win ties via _PROVIDER_PRIORITY) before
    # falling back to fuzzy prefix/version matching.
    direct_provider_models = [
        m
        for m in models
        if not (
            isinstance(m.get("providers"), str)
            and _normalize_model_name(m["providers"]) in _ROUTER_PROVIDERS
        )
    ]
    exact = _find_exact_or_alias_match(
        direct_provider_models, requested_norm=requested_norm, provider_hint=None
    )
    if exact:
        return exact
    exact_any = _find_exact_or_alias_match(
        models, requested_norm=requested_norm, provider_hint=None
    )
    if exact_any:
        return exact_any

    best = _find_best_match(
        direct_provider_models, requested_norm=requested_norm, provider_hint=None
    )
    if best:
        return best

    return _find_best_match(models, requested_norm=requested_norm, provider_hint=None)


# A known price does not add a model to the list available for inference.
# Historical/retired models kept here still price saved references and logs
# without appearing in new-choice pickers.
_PRICING_MODELS = [
    *AVAILABLE_MODELS,
    # The Fast variant is its own, dearer price, not a version of the standard.
    {
        "model_name": "azure_ai/claude-opus-5-5-fast",
        "providers": "azure",
        "pricing": {
            "input_per_1M_tokens": 8,
            "output_per_1M_tokens": 40,
            "cached_input_per_1M_tokens": 0.4,
        },
    },
    {
        "model_name": "o4-mini",
        "providers": "openai",
        "pricing": {"input_per_1M_tokens": 1.1, "output_per_1M_tokens": 4.4},
    },
    {
        "model_name": "o3-mini",
        "providers": "openai",
        "pricing": {"input_per_1M_tokens": 1.1, "output_per_1M_tokens": 4.4},
    },
    {
        "model_name": "o1",
        "providers": "openai",
        "pricing": {"input_per_1M_tokens": 15, "output_per_1M_tokens": 60},
    },
    {
        "model_name": "o1-2024-12-17",
        "providers": "openai",
        "pricing": {"input_per_1M_tokens": 15, "output_per_1M_tokens": 60},
    },
    {
        "model_name": "deepseek-coder",
        "providers": "deepseek",
        "pricing": {"input_per_1M_tokens": 1, "output_per_1M_tokens": 1},
    },
    {
        "model_name": "vertex_ai/gemini-1.5-pro-002",
        "providers": "vertex_ai",
        "pricing": {"input_per_1M_tokens": 3.5, "output_per_1M_tokens": 10.5},
    },
    {
        "model_name": "vertex_ai/gemini-1.5-flash-002",
        "providers": "vertex_ai",
        "pricing": {"input_per_1M_tokens": 0.35, "output_per_1M_tokens": 1.05},
    },
    {
        "model_name": "vertex_ai/gemini-2.5-flash-preview-05-20",
        "providers": "vertex_ai",
        "pricing": {"input_per_1M_tokens": 0.35, "output_per_1M_tokens": 1.05},
    },
    # Retired catalog models retained for historical pricing only (not selectable in pickers).
    {
        "model_name": "gemini-1.5-pro",
        "providers": "vertex_ai",
        "pricing": {"input_per_1M_tokens": 1.25, "output_per_1M_tokens": 5.0},
    },
    {
        "model_name": "gemini-1.5-flash",
        "providers": "vertex_ai",
        "pricing": {"input_per_1M_tokens": 0.075, "output_per_1M_tokens": 0.30},
    },
    {
        "model_name": "openrouter/google/gemini-pro-1.5",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 1.25, "output_per_1M_tokens": 5.0},
    },
    {
        "model_name": "openrouter/anthropic/claude-3-opus",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 15.0, "output_per_1M_tokens": 75.0},
    },
    {
        "model_name": "openrouter/anthropic/claude-3-sonnet",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 3.0, "output_per_1M_tokens": 15.0},
    },
    {
        "model_name": "openrouter/anthropic/claude-3.5-sonnet:beta",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 3.0, "output_per_1M_tokens": 15.0},
    },
    {
        "model_name": "openrouter/anthropic/claude-3-haiku",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 0.25, "output_per_1M_tokens": 1.25},
    },
    {
        "model_name": "openrouter/anthropic/claude-3-haiku-20240307",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 0.25, "output_per_1M_tokens": 1.25},
    },
    {
        "model_name": "openrouter/meta-llama/llama-3-70b-instruct",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 0.12, "output_per_1M_tokens": 0.12},
    },
    {
        "model_name": "openrouter/meta-llama/llama-3-70b-instruct:nitro",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 0.12, "output_per_1M_tokens": 0.12},
    },
    {
        "model_name": "openrouter/meta-llama/llama-3-8b-instruct:extended",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 0.06, "output_per_1M_tokens": 0.06},
    },
    {
        "model_name": "openrouter/meta-llama/llama-3-8b-instruct:free",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 0.0, "output_per_1M_tokens": 0.0},
    },
    {
        "model_name": "openrouter/mistralai/mistral-7b-instruct:free",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 0.0, "output_per_1M_tokens": 0.0},
    },
    # Mistral Large 2 on OpenRouter, the gateway price DB's rate. Without this
    # row the name fell to Mistral Large 3 (-2512) at 0.5/1.5.
    {
        "model_name": "openrouter/mistralai/mistral-large",
        "providers": "openrouter",
        "pricing": {"input_per_1M_tokens": 2.0, "output_per_1M_tokens": 6.0},
    },
]


def _has_numeric_pricing(pricing: dict) -> bool:
    """Return True if the pricing dict contains at least one finite numeric rate.

    Some catalog entries carry placeholder pricing that is present for display
    but not priceable (for example ``{"details": "Varies by deployment..."}``,
    ``{"per_1M_tokens": "pay-per-token"}``, or ``{"per_image": "N/A"}``).
    ``calculate_total_cost`` treats dicts without a numeric rate as unpriced so
    they route through fallback/unknown pricing instead of silently reporting
    verified ``available_models`` $0.

    ``bool`` is excluded because ``isinstance(True, int)`` is True.
    """
    return any(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        for value in pricing.values()
    )


@lru_cache(maxsize=512)
def get_model_pricing(model_name: str) -> dict | None:
    """
    Get pricing information for a model.

    Args:
        model_name: The model identifier

    Returns:
        Pricing dict with various structures depending on model type:

        For LLM/Chat models:
            {"input_per_1M_tokens": float, "output_per_1M_tokens": float}

        For TTS (Text-to-Speech) models:
            {"input_per_1M_characters": float}

        For STT (Speech-to-Text) models:
            {"input_per_minute": float}

        Returns None if model not found or pricing not available
    """
    from evaluations.decision_models import is_decision_model

    if is_decision_model(model_name):
        from evaluations.decision_pricing import calculate_decision_cost

        cost = calculate_decision_cost(model_name, {"input_tokens": 1000000})
        return {"input_per_1M_tokens": cost["total_cost"], "output_per_1M_tokens": 0.0}
    model_info = _resolve_model_info(model_name, _PRICING_MODELS)
    if model_info and "pricing" in model_info:
        return model_info["pricing"].copy()  # Return a copy to prevent mutations
    return None


def list_available_models(
    mode: str | None = None, provider: str | None = None
) -> list[str]:
    """
    List all available model names, optionally filtered.

    Args:
        mode: Filter by mode (e.g., "chat", "tts", "stt")
        provider: Filter by provider (e.g., "openai", "anthropic")

    Returns:
        List of model names

    Example:
        >>> models = list_available_models(mode="chat", provider="openai")
        >>> "gpt-4o" in models
        True
    """
    models = AVAILABLE_MODELS

    if mode:
        models = [m for m in models if m.get("mode") == mode]
    if provider:
        models = [m for m in models if m.get("providers") == provider]

    return [
        m["model_name"]
        for m in models
        if "model_name" in m and isinstance(m["model_name"], str)
    ]


# def clear_pricing_cache() -> None:
#     """
#     Clear the LRU cache for pricing lookups.

#     Useful for testing or if AVAILABLE_MODELS is updated at runtime.
#     """
#     get_model_info.cache_clear()
#     get_model_pricing.cache_clear()

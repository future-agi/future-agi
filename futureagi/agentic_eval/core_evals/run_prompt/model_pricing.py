import json
import math
import re
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from agentic_eval.core_evals.run_prompt import available_models as _available_models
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
    # Preview/exp suffixes allow optional date stamps only, so modality suffixes
    # such as -preview-tts never hijack a base chat model.
    r"|-(?:preview|exp)(?:-(?:\d{4}-\d{2}-\d{2}|\d{2}-\d{4}|\d{2}-\d{2}|\d{4}|\d{8}))?"
    r"|-beta"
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
    exact_matches = [
        model
        for model in models
        if isinstance(model.get("model_name"), str)
        and _normalize_model_name(model["model_name"]) == requested_norm
    ]
    if exact_matches:
        return _pick_best_candidate(
            exact_matches,
            provider_hint=provider_hint,
            prefer_unprefixed=prefer_unprefixed,
        )

    # 1b) Same full name with the alternate Claude version spelling.
    normalized_matches = [
        model
        for model in models
        if isinstance(model.get("model_name"), str)
        and claude_price_key(_normalize_model_name(model["model_name"]))
        == requested_key
    ]
    if normalized_matches:
        return _pick_best_candidate(
            normalized_matches,
            provider_hint=provider_hint,
            prefer_unprefixed=prefer_unprefixed,
        )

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
    # By its exact name only, so that no other name finds a retired model.
    retired_models: list[dict[str, Any]] = list(
        getattr(_available_models, "RETIRED_MODELS", ())
    )
    for model in retired_models:
        if model["model_name"] == model_name:
            return model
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


try:
    from ee.prompts.additional_models import EE_ONLY_PRICING_MODELS
except ImportError:
    _EE_ONLY_PRICING_MODELS: list[dict[str, Any]] = []
else:
    _EE_ONLY_PRICING_MODELS = EE_ONLY_PRICING_MODELS


# A known price does not add a model to the list available for inference.
# Historical/retired models kept here still price saved references and logs
# without appearing in new-choice pickers.
_PRICING_MODELS = [
    *AVAILABLE_MODELS,
    *_EE_ONLY_PRICING_MODELS,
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
    # Platform-configured models priced per token without adding them to pickers.
    {
        "model_name": "perplexity/sonar-pro",
        "providers": "perplexity",
        "pricing": {"input_per_1M_tokens": 3.0, "output_per_1M_tokens": 15.0},
    },
    {
        "model_name": "vertex_ai/gemini-3-pro-preview",
        "providers": "vertex_ai",
        "pricing": {
            "input_per_1M_tokens": 2.0,
            "cached_input_per_1M_tokens": 0.2,
            "output_per_1M_tokens": 12.0,
        },
    },
    {
        "model_name": "vertex_ai/gemini-2.5-pro",
        "providers": "vertex_ai",
        "pricing": {
            "input_per_1M_tokens": 1.25,
            "cached_input_per_1M_tokens": 0.125,
            "output_per_1M_tokens": 10.0,
        },
    },
    {
        "model_name": "vertex_ai/gemini-2.5-flash",
        "providers": "vertex_ai",
        "pricing": {
            "input_per_1M_tokens": 0.3,
            "cached_input_per_1M_tokens": 0.03,
            "output_per_1M_tokens": 2.5,
        },
    },
    {
        "model_name": "vertex_ai/gemini-2.5-flash-lite",
        "providers": "vertex_ai",
        "pricing": {
            "input_per_1M_tokens": 0.1,
            "cached_input_per_1M_tokens": 0.01,
            "output_per_1M_tokens": 0.4,
        },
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
    # Platform-fixed fallback models retained for pricing only (not selectable in pickers).
    {
        "model_name": "claude-sonnet-4-20250514",
        "providers": "anthropic",
        "pricing": {
            "input_per_1M_tokens": 3.0,
            "cached_input_per_1M_tokens": 0.3,
            "output_per_1M_tokens": 15.0,
        },
    },
    {
        "model_name": "gpt-5.1",
        "providers": "openai",
        "pricing": {
            "input_per_1M_tokens": 1.25,
            "cached_input_per_1M_tokens": 0.125,
            "output_per_1M_tokens": 10.0,
        },
    },
    {
        "model_name": "anthropic.claude-3-5-sonnet-20240620-v1:0",
        "providers": "bedrock",
        "pricing": {
            "input_per_1M_tokens": 3.0,
            "cached_input_per_1M_tokens": 0.3,
            "output_per_1M_tokens": 15.0,
        },
    },
    # Retired Groq models kept for historical usage pricing only.
    {
        "model_name": "groq/llama3-8b-8192",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 0.5, "output_per_1M_tokens": 0.5},
    },
    {
        "model_name": "groq/llama3-70b-8192",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 0.5, "output_per_1M_tokens": 0.5},
    },
    {
        "model_name": "groq/gemma2-9b-it",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 0.2, "output_per_1M_tokens": 0.2},
    },
    {
        "model_name": "groq/distil-whisper-large-v3-en",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 0.4, "output_per_1M_tokens": 0.4},
    },
    {
        "model_name": "groq/meta-llama/llama-4-maverick-17b-128e-instruct",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 0.2, "output_per_1M_tokens": 0.6},
    },
    {
        "model_name": "groq/compound-beta",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 1.0, "output_per_1M_tokens": 1.0},
    },
    {
        "model_name": "groq/playai-tts-arabic",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 0.6, "output_per_1M_tokens": 0.6},
    },
    {
        "model_name": "groq/compound-beta-mini",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 0.4, "output_per_1M_tokens": 0.4},
    },
    {
        "model_name": "groq/playai-tts",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 0.5, "output_per_1M_tokens": 0.5},
    },
    {
        "model_name": "groq/deepseek-r1-distill-llama-70b",
        "providers": "groq",
        "pricing": {"input_per_1M_tokens": 1.5, "output_per_1M_tokens": 1.5},
    },
]


# Dated per-token prices, by exact model id. A byte copy of
# agentcc-gateway/internal/modeldb/price_schedule.json (a test checks it).
_SCHEDULE_PATH = Path(__file__).with_name("price_schedule.json")
_SCHEDULE_ROW_FIELDS = frozenset(
    {
        "input_cost_per_token",
        "output_cost_per_token",
        "cache_read_input_token_cost",
        "output_cost_per_reasoning_token",
        "input_cost_per_token_batches",
        "output_cost_per_token_batches",
        "cache_read_input_token_cost_batches",
    }
)
# A key's first row may begin no later than this, so no usage predates it.
_SCHEDULE_FIRST_ROW_LATEST = datetime(2026, 1, 1, tzinfo=UTC)
# Catalogue per-1M field -> schedule per-token field.
_PER_1M_FROM_ROW = (
    ("input_per_1M_tokens", "input_cost_per_token"),
    ("output_per_1M_tokens", "output_cost_per_token"),
    ("cached_input_per_1M_tokens", "cache_read_input_token_cost"),
)

_ScheduleRow = tuple[datetime, dict[str, float]]


def _load_price_schedule(text: str | bytes) -> dict[str, tuple[_ScheduleRow, ...]]:
    """Parse and check a schedule file; raise ValueError if it is bad.

    Every row declares all seven rates and nothing else, each a positive finite
    number; a key's rows are in ascending date order and its first row begins
    no later than 2026-01-01T00:00:00Z.
    """
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"price schedule: not JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("price schedule: not an object")
    unknown = set(doc) - {"_about", "models"}
    if unknown:
        raise ValueError(f"price schedule: unknown fields {sorted(unknown)}")
    models = doc.get("models")
    if not isinstance(models, dict) or not models:
        raise ValueError("price schedule: no models")

    schedule: dict[str, tuple[_ScheduleRow, ...]] = {}
    for key, rows in models.items():
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"price schedule: {key}: no rows")
        parsed: list[_ScheduleRow] = []
        for i, row in enumerate(rows):
            where = f"price schedule: {key} row {i}"
            if not isinstance(row, dict):
                raise ValueError(f"{where}: not an object")
            fields = set(row) - {"from"}
            if fields != _SCHEDULE_ROW_FIELDS or "from" not in row:
                raise ValueError(
                    f"{where}: fields must be 'from' and {sorted(_SCHEDULE_ROW_FIELDS)}"
                )
            try:
                start = datetime.fromisoformat(row["from"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{where}: bad 'from'") from exc
            if start.tzinfo is None or start.utcoffset() is None:
                raise ValueError(f"{where}: 'from' has no UTC offset")
            start = start.astimezone(UTC)
            if i == 0 and start > _SCHEDULE_FIRST_ROW_LATEST:
                raise ValueError(f"{where}: first row begins after 2026-01-01")
            if parsed and start <= parsed[-1][0]:
                raise ValueError(f"{where}: rows must be in ascending date order")
            rates: dict[str, float] = {}
            for field in _SCHEDULE_ROW_FIELDS:
                value = row[field]
                if (
                    isinstance(value, bool)
                    or not isinstance(value, int | float)
                    or not math.isfinite(value)
                    or value <= 0
                ):
                    raise ValueError(f"{where}: {field} must be positive and finite")
                rates[field] = float(value)
            parsed.append((start, rates))
        schedule[key] = tuple(parsed)
    return schedule


_PRICE_SCHEDULE = _load_price_schedule(_SCHEDULE_PATH.read_bytes())

# These catalogue rows priced per 1k characters, so token usage cost nothing on
# them. Their token prices apply from this instant; usage before it keeps the
# old pricing, so nothing already used is priced again.
TOKEN_PRICES_FROM = datetime(2027, 2, 1, tzinfo=UTC)
_PRICES_BEFORE: dict[str, dict[str, float]] = {
    f"gemini/{name}": {
        "input_per_1k_characters": input_rate,
        "output_per_1k_characters": output_rate,
    }
    for name, input_rate, output_rate in (
        ("gemini-2.5-pro", 0.000125, 0.001),
        ("gemini-2.5-flash", 3.5e-05, 0.00014),
        ("gemini-2.5-flash-lite", 1e-05, 4e-05),
        ("gemini-2.0-flash", 1e-05, 4e-05),
        ("gemini-2.0-flash-lite", 1e-05, 4e-05),
    )
}


def _utcnow() -> datetime:
    """The pricing clock: the instant prices are read at when none is given."""
    return datetime.now(UTC)


def pricing_now() -> datetime:
    """The pricing clock's current instant, for a caller that keeps the
    instant its prices were read at and reads them there again later."""
    return _utcnow()


def _pricing_instant(at: datetime | None) -> datetime:
    if at is None:
        return _utcnow()
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("a pricing instant must be timezone-aware")
    return at


def _row_in_force(key: str, at: datetime) -> dict[str, float] | None:
    """The rates of the last row of ``key`` whose start is not after ``at``."""
    in_force = None
    for start, rates in _PRICE_SCHEDULE.get(key, ()):
        if start > at:
            break
        in_force = rates
    return in_force


def _per_1m(per_token: float) -> float:
    # Through Decimal, so 7.5e-08 becomes exactly 0.075, as the catalogue has it.
    return float(Decimal(str(per_token)) * 1_000_000)


def scheduled_rates(
    exact_key: str, at: datetime | None = None
) -> dict[str, float] | None:
    """Per-token input, output and cache-read rates in force at ``at`` (the
    clock when None) for an exact scheduled model id, else None.

    For readers of the litellm package table: the key must match a scheduled
    id exactly, so reseller ids (``openrouter/...``) and other spellings never
    match.
    """
    rates = _row_in_force(exact_key, _pricing_instant(at))
    if rates is None:
        return None
    return {field: rates[field] for _, field in _PER_1M_FROM_ROW}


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


# Provider names the gateway files under another table prefix
# (agentcc-gateway/internal/modeldb providerDBPrefixes): a name under one is
# that seller's own, priced at the table prefix's rows, as the gateway does.
_SCHEDULE_PREFIX_ALIASES = {"google": "gemini", "vertex": "vertex_ai"}


def _schedule_key(model_name: str, resolved_name: str) -> str | None:
    """The schedule key whose rows price ``model_name``, else None.

    A bare name, or one with the resolved entry's own provider prefix, takes
    that entry's rows. A name under another prefix that resolved by its tail
    takes the rows of that prefix's own spelling when the schedule lists one
    (``vertex_ai/gemini-3.8-flash`` resolving to the gemini/ entry), and
    otherwise keeps the catalogue price: a schedule row is the named seller's
    own price, and "groq/" or "github_copilot/" have none. The gateway's
    "google/" and "vertex/" count as "gemini/" and "vertex_ai/".
    """
    requested = _normalize_model_name(model_name)
    if "/" not in requested:
        return resolved_name
    prefix = requested.split("/", 1)[0]
    prefix = _SCHEDULE_PREFIX_ALIASES.get(prefix, prefix)
    resolved = _normalize_model_name(resolved_name)
    if "/" not in resolved:
        return None
    resolved_prefix, tail = resolved.split("/", 1)
    if prefix == resolved_prefix:
        return resolved_name
    own_key = f"{prefix}/{tail}"
    return own_key if own_key in _PRICE_SCHEDULE else None


@lru_cache(maxsize=512)
def _catalogue_pricing(model_name: str) -> tuple[str, dict] | None:
    """The resolved catalogue model name and its undated pricing.

    The pricing dict is the catalogue's own: callers copy it, never mutate it.
    """
    model_info = _resolve_model_info(model_name, _PRICING_MODELS)
    if model_info and "pricing" in model_info:
        return model_info["model_name"], model_info["pricing"]
    return None


def get_model_pricing(model_name: str, at: datetime | None = None) -> dict | None:
    """
    Get pricing information for a model.

    Args:
        model_name: The model identifier
        at: The instant to price at, timezone-aware (the clock, in UTC, when
            None). A scheduled model's per-1M token prices are those of the
            schedule row in force then, for a bare name, one with the
            entry's own provider prefix, or one whose own spelling the
            schedule lists. A naive datetime raises ValueError.

    Returns:
        Pricing dict with various structures depending on model type:

        For LLM/Chat models:
            {"input_per_1M_tokens": float, "output_per_1M_tokens": float}

        For TTS (Text-to-Speech) models:
            {"input_per_1M_characters": float}

        For STT (Speech-to-Text) models:
            {"input_per_minute": float}

        Returns None if model not found or pricing not available.
        Each call returns a new dict.
    """
    from evaluations.decision_models import is_decision_model

    if is_decision_model(model_name):
        from evaluations.decision_pricing import calculate_decision_cost

        cost = calculate_decision_cost(model_name, {"input_tokens": 1000000})
        return {"input_per_1M_tokens": cost["total_cost"], "output_per_1M_tokens": 0.0}
    instant = _pricing_instant(at)
    resolved = _catalogue_pricing(model_name)
    if resolved is None:
        return None
    resolved_name, catalogue_pricing = resolved
    if instant < TOKEN_PRICES_FROM and resolved_name in _PRICES_BEFORE:
        return dict(_PRICES_BEFORE[resolved_name])
    return _dated_pricing(model_name, resolved_name, catalogue_pricing, instant)


def _dated_pricing(
    model_name: str, resolved_name: str, catalogue_pricing: dict, instant: datetime
) -> dict:
    """A new dict: ``catalogue_pricing`` with the per-1M token prices of the
    schedule row in force at ``instant``, where ``model_name`` takes one."""
    pricing = catalogue_pricing.copy()  # The cached catalogue dict never changes
    schedule_key = _schedule_key(model_name, resolved_name)
    rates = _row_in_force(schedule_key, instant) if schedule_key is not None else None
    if rates is not None:
        # Only fields the entry already prices: 3.6 Flash gets no cached rate.
        for per_1m_field, row_field in _PER_1M_FROM_ROW:
            if per_1m_field in pricing:
                pricing[per_1m_field] = _per_1m(rates[row_field])
    return pricing


def platform_price_instant(at: datetime | None = None) -> datetime | None:
    """The instant the platform's own AI features are priced at: ``at`` (None
    is the clock), but never after ``settings.PLATFORM_AI_PRICES_AT``.

    With that setting, the default on Cloud, a later row of the schedule does
    not change what customers pay for these features. The gateway, trace costs
    and a customer's own prompt runs do not call this.
    """
    from django.conf import settings

    held = getattr(settings, "PLATFORM_AI_PRICES_AT", None)
    return at if held is None else min(_pricing_instant(at), held)


# Input and output price per 1M tokens that the platform's own AI features charge
# for these catalogue entries where PLATFORM_AI_PRICES_AT is set. The catalogue
# has their newer list price without a date; here it counts from the day below.
_PLATFORM_RATES = {
    "gpt-6.2-astra": (4.0, 20.0),
    "mistral/mistral-large-latest": (0.5, 1.5),
}
_PLATFORM_RATES_END = datetime(2027, 1, 1, tzinfo=UTC)


def _with_platform_rates(pricing: dict, resolved_name: str, instant: datetime) -> dict:
    """``pricing``, the caller's own dict, with the rates above where they count."""
    rates = _PLATFORM_RATES.get(resolved_name)
    if rates is not None and instant < _PLATFORM_RATES_END:
        pricing["input_per_1M_tokens"], pricing["output_per_1M_tokens"] = rates
    return pricing


def platform_model_pricing(model_name: str, at: datetime | None = None) -> dict | None:
    """``get_model_pricing`` at the rates the platform's own AI features charge
    for usage at ``at`` (None is the clock)."""
    from django.conf import settings

    instant = platform_price_instant(at)
    pricing = get_model_pricing(model_name, at=instant)
    if pricing is None or getattr(settings, "PLATFORM_AI_PRICES_AT", None) is None:
        return pricing
    resolved = _catalogue_pricing(model_name)
    if resolved is None:
        return pricing
    return _with_platform_rates(pricing, resolved[0], _pricing_instant(instant))


def platform_model_cost(
    model_name: str, gateway_cost: float, at: datetime | None = None
) -> float:
    """``gateway_cost``, what the gateway said a call at ``at`` (None is a call
    just made) cost, at the rates of ``platform_model_pricing``: the gateway
    prices at those of the schedule.

    Token prices are compared, whatever the instants: the gateway charges by
    the token also where the catalogue's older pricing was per character.
    """
    from django.conf import settings

    from evaluations.decision_models import is_decision_model

    held = getattr(settings, "PLATFORM_AI_PRICES_AT", None)
    if held is None or is_decision_model(model_name):
        return gateway_cost
    resolved = _catalogue_pricing(model_name)
    if resolved is None:
        return gateway_cost
    instant = _pricing_instant(at)
    held = min(instant, held)
    now = _dated_pricing(model_name, *resolved, instant)
    then = _with_platform_rates(
        _dated_pricing(model_name, *resolved, held), resolved[0], held
    )
    if then == now:
        return gateway_cost
    # A call's token mix is not known here. One step moves all rates alike
    # (tests check); if a later one does not, take the lowest.
    factor: float = min(
        then[field] / now[field] for field, _ in _PER_1M_FROM_ROW if field in now
    )
    return gateway_cost * factor


def price_changes(model_name: str) -> tuple[datetime, ...]:
    """The instants at which ``model_name``'s price changes, in order: the
    starts of its scheduled rows, and of token prices that replace older
    catalogue pricing. Each price holds from its start (inclusive) to the
    next. Empty for a model priced the same at every instant.

    Found as get_model_pricing finds the rows (a model the catalogue lacks is
    looked up by its exact id, as scheduled_rates does), so a caller summing
    usage over time can price each stretch at an instant inside it.
    """
    from evaluations.decision_models import is_decision_model

    if is_decision_model(model_name):
        return ()
    resolved = _catalogue_pricing(model_name)
    key: str | None = (
        model_name if resolved is None else _schedule_key(model_name, resolved[0])
    )
    starts = set()
    if resolved is not None and resolved[0] in _PRICES_BEFORE:
        starts.add(TOKEN_PRICES_FROM)
    if key is not None:
        starts.update(start for start, _rates in _PRICE_SCHEDULE.get(key, ()))
    return tuple(sorted(starts))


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

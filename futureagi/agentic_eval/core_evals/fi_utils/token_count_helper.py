import math
from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog
import tiktoken

logger = structlog.get_logger(__name__)

# Default pricing constants for fallback when pricing data is unavailable or invalid
DEFAULT_IMAGE_COST_PER_IMAGE = (
    0.04  # Default cost per image for image generation models
)

OPENAI_MODEL_ENCODINGS = {
    "gpt-3.5-turbo-0613": "cl100k_base",
    "gpt-3.5-turbo-16k-0613": "cl100k_base",
    "gpt-4-0613": "cl100k_base",
    "gpt-4-32k-0613": "cl100k_base",
    # chat
    "gpt-4o": "o200k_base",
    "gpt-4": "cl100k_base",
    "gpt-3.5-turbo": "cl100k_base",
    "gpt-3.5": "cl100k_base",  # Common shorthand
    "gpt-35-turbo": "cl100k_base",  # Azure deployment name
    # base
    "davinci-002": "cl100k_base",
    "babbage-002": "cl100k_base",
    # embeddings
    "text-embedding-ada-002": "cl100k_base",
    "text-embedding-3-small": "cl100k_base",
    "text-embedding-3-large": "cl100k_base",
    # DEPRECATED MODELS
    # text (DEPRECATED)
    "text-davinci-003": "p50k_base",
    "text-davinci-002": "p50k_base",
    "text-davinci-001": "r50k_base",
    "text-curie-001": "r50k_base",
    "text-babbage-001": "r50k_base",
    "text-ada-001": "r50k_base",
    "davinci": "r50k_base",
    "curie": "r50k_base",
    "babbage": "r50k_base",
    "ada": "r50k_base",
    # code (DEPRECATED)
    "code-davinci-002": "p50k_base",
    "code-davinci-001": "p50k_base",
    "code-cushman-002": "p50k_base",
    "code-cushman-001": "p50k_base",
    "davinci-codex": "p50k_base",
    "cushman-codex": "p50k_base",
    # edit (DEPRECATED)
    "text-davinci-edit-001": "p50k_edit",
    "code-davinci-edit-001": "p50k_edit",
    # old embeddings (DEPRECATED)
    "text-similarity-davinci-001": "r50k_base",
    "text-similarity-curie-001": "r50k_base",
    "text-similarity-babbage-001": "r50k_base",
    "text-similarity-ada-001": "r50k_base",
    "text-search-davinci-doc-001": "r50k_base",
    "text-search-curie-doc-001": "r50k_base",
    "text-search-babbage-doc-001": "r50k_base",
    "text-search-ada-doc-001": "r50k_base",
    "code-search-babbage-code-001": "r50k_base",
    "code-search-ada-code-001": "r50k_base",
    # open source
    "gpt2": "gpt2",
    "gpt-2": "gpt2",  # Maintains consistency with gpt-4
}


def get_prompt_tokens_openai_chat_completion(
    prompt: list[dict[str, Any]], language_model_id: str
):
    """
    gets the prompt tokens given the prompt for the openai chat model completion
    """
    if prompt is None:
        raise ValueError("prompt is None")

    if language_model_id in OPENAI_MODEL_ENCODINGS:
        tokens_per_message = 3
        tokens_per_name = 1
    elif "gpt-3.5-turbo" in language_model_id:
        return get_prompt_tokens_openai_chat_completion(
            prompt=prompt, language_model_id="gpt-3.5-turbo-0613"
        )
    elif "gpt-4" in language_model_id:
        return get_prompt_tokens_openai_chat_completion(
            prompt=prompt, language_model_id="gpt-4-0613"
        )
    else:
        raise ValueError(f"Language model {language_model_id} is not supported")

    try:
        encoding = tiktoken.get_encoding(OPENAI_MODEL_ENCODINGS[language_model_id])
    except KeyError:
        return None

    try:
        num_tokens = 0
        for message in prompt:
            num_tokens += tokens_per_message
            for key, value in message.items():
                num_tokens += len(encoding.encode(value))
                if key == "name":
                    num_tokens += tokens_per_name
        num_tokens += 3
        return num_tokens
    except Exception as e:
        raise e


def get_completion_tokens_openai_chat_completion(response: str, language_model_id: str):
    """
    gets the completion tokens given the prompt response from the openai chat model completion
    """
    if response is None:
        raise ValueError("response is None")
    try:
        if language_model_id in {
            "gpt-3.5-turbo-0613",
            "gpt-3.5-turbo-16k-0613",
            "gpt-4-0613",
            "gpt-4-32k-0613",
        }:
            encoding = tiktoken.get_encoding(OPENAI_MODEL_ENCODINGS[language_model_id])
        elif "gpt-3.5-turbo" in language_model_id:
            return get_completion_tokens_openai_chat_completion(
                response=response, language_model_id="gpt-3.5-turbo-0613"
            )
        elif "gpt-4" in language_model_id:
            return get_completion_tokens_openai_chat_completion(
                response=response, language_model_id="gpt-4-0613"
            )
        else:
            raise ValueError(f"Language model {language_model_id} is not supported")
    except KeyError:
        return None

    try:
        tokens = len(encoding.encode(response))
        return tokens
    except Exception as e:
        raise e


def get_token_usage_openai_completion(text: str, language_model_id: str):
    """
    gets the token usage given the text and language_model_id for openai completion
    """
    if text is None:
        raise ValueError("text is None")
    try:
        encoding = tiktoken.get_encoding(OPENAI_MODEL_ENCODINGS[language_model_id])
    except KeyError:
        return None

    try:
        tokens = len(encoding.encode(text))
        return tokens
    except Exception as e:
        raise e


# Default fallback pricing for different model types when model is not found
# in AVAILABLE_MODELS. These are conservative estimates based on common pricing.

# LLM/Chat models - token-based pricing (default)
DEFAULT_FALLBACK_PRICING = {"input_per_1M_tokens": 0.15, "output_per_1M_tokens": 0.60}

# Image generation models - per-image pricing
# Conservative default estimate (~$0.04 per image)
DEFAULT_IMAGE_FALLBACK_PRICING = {"per_image": 0.04}

# TTS (Text-to-Speech) models - character-based pricing
# Conservative default estimate (~$15 per 1M characters)
DEFAULT_TTS_FALLBACK_PRICING = {"input_per_1M_characters": 15.0}

# STT (Speech-to-Text) models - minute-based pricing
# Conservative default estimate (~$0.006 per minute)
DEFAULT_STT_FALLBACK_PRICING = {"input_per_minute": 0.006}


def _nonnegative_number(value: Any) -> bool:
    """Finite number >= 0. Bool is excluded because it is an int subclass."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value >= 0


def optional_usage_count(value: object) -> int | None:
    """Parse a reported whole count, preserving zero without fabricating usage."""
    if not isinstance(value, (int, str, float)) or isinstance(value, bool):
        return None
    if isinstance(value, float) and (
        not math.isfinite(value) or not value.is_integer()
    ):
        return None
    try:
        count = int(value)
        return count if count >= 0 else None
    except (ValueError, OverflowError):
        return None


def _reported_count(value: object) -> int | float | None:
    """``value`` as a token count, or None when it is not one."""
    if isinstance(value, str):
        return optional_usage_count(value)
    if isinstance(value, Decimal):
        value = float(value)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def billable_count(value: object) -> int | float:
    """A reported token count that cost arithmetic can use: 0 unless it is a
    positive, finite number."""
    return _reported_count(value) or 0


def cached_prompt_tokens(usage: Any) -> int:
    """The cache-read input tokens in ``usage``, a mapping or an object, under
    whichever name the provider or LiteLLM gave them.

    ``cached_input_tokens``, when it is a count (0 included), wins. Callers
    cap the result at their prompt count.
    """

    def field(source: Any, name: str) -> Any:
        if isinstance(source, Mapping):
            return source.get(name)
        return getattr(source, name, None)

    own = _reported_count(field(usage, "cached_input_tokens"))
    if own is not None:
        return int(own)
    return int(
        billable_count(field(usage, "cache_read_input_tokens"))
        or billable_count(field(field(usage, "prompt_tokens_details"), "cached_tokens"))
    )


def optional_audio_seconds(value: object) -> float | None:
    """Parse a reported non-negative audio duration in seconds."""
    if not isinstance(value, (int, str, float)) or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _warn_unknown_pricing(model_name: str, pricing: dict) -> None:
    logger.warning(
        f"Unknown pricing structure for model '{model_name}': {pricing}",
        model=model_name,
        pricing=pricing,
    )


def _per_1k_character_costs(
    pricing: dict, token_usage: dict
) -> tuple[float, float] | None:
    """Bill ``input_per_1k_characters`` / ``output_per_1k_characters``.

    Returns None when a priced rate is not a usable number (unknown unit).
    Returns ``(0.0, 0.0)`` when a positive rate has no measured character count,
    so the caller does not apply a token rate. Token counts are never characters.
    """
    prompt_cost = 0.0
    completion_cost = 0.0
    saw_rate = False
    for side in ("input", "output"):
        rate_key = f"{side}_per_1k_characters"
        if rate_key not in pricing:
            continue
        saw_rate = True
        rate = pricing[rate_key]
        count = token_usage.get(f"{side}_characters")
        if not _nonnegative_number(rate):
            return None
        # Every priced side needs a measured count. A partial count is not billed.
        if rate != 0 and not _nonnegative_number(count):
            return (0.0, 0.0)
        cost = round(((count or 0) / 1_000) * rate, 6)
        if side == "input":
            prompt_cost = cost
        else:
            completion_cost = cost
    if not saw_rate:
        return None
    return prompt_cost, completion_cost


# ``pricing_source`` of a usage event whose model cost nobody collected: the
# work made model calls, but nothing reads their cost, so the event bills a
# model cost of 0. That is not an unknown price (``"unknown"`` means the price
# list lacks a model), and is kept apart so counts of unknown prices stay clean.
PRICING_SOURCE_NOT_COLLECTED = "not_collected"


def cost_is_unknown(cost: Mapping[str, Any] | None) -> bool:
    """Whether a cost dict is for a model with no known price: no total and the
    source ``"unknown"``. Billing bills such a cost as 0 (``known_total_cost``)
    and flags the usage event with this."""
    cost = cost or {}
    return cost.get("total_cost") is None and cost.get("pricing_source") == "unknown"


def known_total_cost(cost: Mapping[str, Any] | None, **log_fields: Any) -> float:
    """The ``total_cost`` of a cost dict as a number billing can add to.

    A model with no known price reports ``total_cost: None``. Its run is still
    billed (per-run fee on top of 0) and the unknown price is logged so
    operators can price the model, instead of the arithmetic raising and the
    usage event being dropped.
    """
    cost = cost or {}
    total = cost.get("total_cost")
    if total is None and "total_cost" in cost:
        logger.warning(
            "eval_cost_unknown",
            pricing_source=cost.get("pricing_source"),
            **log_fields,
        )
    return total or 0


def usage_cost(
    cost: Mapping[str, Any] | None, **log_fields: Any
) -> tuple[float, dict[str, str]]:
    """The dollars a usage event bills for ``cost``, and the event properties
    that flag an unknown price.

    A model with no known price reports ``total_cost: None`` and
    ``pricing_source: "unknown"``. That bills 0 (and is logged by
    ``known_total_cost``), like an eval run on such a model, and the event says
    so instead of looking like a free call that was priced. Spread the second
    value into the event's ``properties``.
    """
    return (
        known_total_cost(cost, **log_fields),
        {"pricing_source": "unknown"} if cost_is_unknown(cost) else {},
    )


def combined_usage_cost(
    costs: Iterable[tuple[str, Mapping[str, Any] | None]], **log_fields: Any
) -> tuple[float, dict[str, str]]:
    """``usage_cost`` for one event that bills several model objects, each given
    with the name of the part of the work it did.

    ``pricing_source: "unknown"`` makes older plans count 0 for the whole event,
    so it is set only when no part has a known cost. Next to a known cost, the
    parts without a price are logged and named in ``unpriced_parts``.
    """
    known = 0.0
    unknown: dict[str, Mapping[str, Any]] = {}
    for part, cost in costs:
        if cost is not None and cost_is_unknown(cost):
            unknown.setdefault(part, cost)
        else:
            known += known_total_cost(cost, part=part, **log_fields)
    if not unknown:
        return known, {}
    if known <= 0:
        return usage_cost(next(iter(unknown.values())), **log_fields)
    parts = ",".join(sorted(unknown))
    logger.warning("usage_cost_part_unknown", unpriced_parts=parts, **log_fields)
    return known, {"unpriced_parts": parts}


def calculate_total_cost(
    model_name: str,
    token_usage: dict,
    fallback_pricing: dict | None = None,
    *,
    custom_endpoint: bool = False,
    at: datetime | None = None,
    warn_missing: bool = True,
    platform: bool = False,
) -> dict:
    """
    Calculate total cost for a model inference using pricing from AVAILABLE_MODELS.

    Supports multiple pricing models:
    - LLM/Chat: Token-based pricing (input/output tokens)
    - TTS: Character-based pricing (input characters)
    - Per-1k-character: ``input_per_1k_characters`` / ``output_per_1k_characters``,
      billed only when every priced side has a measured character count.
      Token-only usage stays $0 rather than applying a token rate.
    - STT: audio duration via ``input_per_minute`` or ``per_minute_audio``.
      ``per_minute_audio`` is billed only from ``audio_seconds``.

    Unknown units stay $0 and log the existing unknown-pricing warning.
    A model that is missing from the catalog uses the fallback chain below.

    Args:
        model_name: The model identifier (e.g., "gpt-4o", "tts-1", "whisper-1")
        token_usage: Dict with keys depending on model type:
            For LLM: {"prompt_tokens": int, "completion_tokens": int}
            For TTS: {"input_characters": int, "prompt_tokens": int, "completion_tokens": int}
            For STT: {"audio_seconds": float}
        fallback_pricing: Optional custom fallback pricing dict
        custom_endpoint: The caller resolved a custom endpoint, so
            fallback_pricing is that endpoint's configured rate and wins over
            a catalogue entry that only matches the endpoint's name.
        at: The instant the usage happened, timezone-aware; catalogue prices
            are those in force then. None means now.
        warn_missing: Log a warning for a model that is not in the catalogue.
            A caller that prices many requests turns it off and reports the
            models once.
        platform: The cost is charged for one of the platform's own AI
            features, at the prices PLATFORM_AI_PRICES_AT keeps.

    Returns:
        Dict with keys:
            - total_cost (float): Total cost in USD (rounded to 6 decimals)
            - prompt_cost (float): Input cost in USD (rounded to 6 decimals)
            - completion_cost (float): Output cost in USD (rounded to 6 decimals)
            - pricing_source (str): "available_models", "fallback", or "default"
    """
    from agentic_eval.core_evals.run_prompt.model_pricing import (
        _has_numeric_pricing,
        get_model_pricing,
        platform_model_pricing,
    )
    from evaluations.decision_models import is_decision_model

    if is_decision_model(model_name):
        from evaluations.decision_pricing import calculate_decision_cost

        return calculate_decision_cost(model_name, token_usage)

    pricing: dict | None
    if custom_endpoint and fallback_pricing:
        pricing = fallback_pricing
        pricing_source = "fallback"
    else:
        # Try to get pricing from available_models.py. Placeholder entries with
        # no finite numeric rate (e.g. "Varies by deployment", "pay-per-token",
        # "N/A") are treated as missing so they never report verified $0.
        price_of = platform_model_pricing if platform else get_model_pricing
        pricing = price_of(model_name, at=at)
        if isinstance(pricing, dict) and not _has_numeric_pricing(pricing):
            pricing = None
        pricing_source = "available_models"

    # Fallback chain
    if pricing is None:
        # Determine appropriate fallback based on non-zero unit evidence.
        if fallback_pricing:
            pricing = fallback_pricing
            fallback_type = "custom"
        elif token_usage.get("images_generated"):
            # Image generation model
            pricing = DEFAULT_IMAGE_FALLBACK_PRICING
            fallback_type = "default_image"
        elif (
            token_usage.get("input_characters")
            and "output_characters" not in token_usage
        ):
            # TTS model. TTS callers send input characters plus token estimates
            # and never output characters. A chat provider that reports both
            # character counts is not billed as TTS.
            pricing = DEFAULT_TTS_FALLBACK_PRICING
            fallback_type = "default_tts"
        elif token_usage.get("audio_seconds"):
            # STT model
            pricing = DEFAULT_STT_FALLBACK_PRICING
            fallback_type = "default_stt"
        else:
            if warn_missing:
                logger.warning(
                    "unknown_model_pricing",
                    model=model_name,
                    fallback_type="unknown",
                )
            return {
                "total_cost": None,
                "prompt_cost": None,
                "completion_cost": None,
                "pricing_source": "unknown",
            }

        if warn_missing:
            logger.warning(
                f"Model '{model_name}' not found in AVAILABLE_MODELS, using fallback pricing",
                model=model_name,
                fallback_type=fallback_type,
            )
        pricing_source = "fallback" if fallback_pricing else "default"

    # Detect pricing type and calculate accordingly
    prompt_cost = 0.0
    completion_cost = 0.0

    # Token-based and multimodal input pricing (LLM/Chat, embedding, vision).
    # Embeddings omit output_per_1M_tokens; multimodal models may also specify
    # input_per_image or its image_input_per_image alias.
    if (
        "input_per_1M_tokens" in pricing
        or "output_per_1M_tokens" in pricing
        or "input_per_image" in pricing
        or "image_input_per_image" in pricing
    ):
        input_cost_per_1M = pricing.get("input_per_1M_tokens", 0)
        output_cost_per_1M = pricing.get("output_per_1M_tokens", 0)
        cached_input_rate = pricing.get("cached_input_per_1M_tokens")
        has_input_image_rate = (
            "input_per_image" in pricing or "image_input_per_image" in pricing
        )
        input_image_rate = pricing.get(
            "input_per_image", pricing.get("image_input_per_image")
        )
        rates = [input_cost_per_1M, output_cost_per_1M]
        if cached_input_rate is not None:
            rates.append(cached_input_rate)
        if has_input_image_rate:
            rates.append(input_image_rate)
        if not all(_nonnegative_number(rate) for rate in rates):
            _warn_unknown_pricing(model_name, pricing)
        else:
            # Provider usage includes cache reads in prompt_tokens. Price that subset at
            # the model's cache-read rate when the catalog declares one.
            prompt_tokens = billable_count(token_usage.get("prompt_tokens"))
            completion_tokens = billable_count(token_usage.get("completion_tokens"))
            cached_input_tokens = min(cached_prompt_tokens(token_usage), prompt_tokens)
            if cached_input_rate is None:
                prompt_cost = round((prompt_tokens / 1_000_000) * input_cost_per_1M, 6)
            else:
                uncached_input_tokens = prompt_tokens - cached_input_tokens
                prompt_cost = round(
                    (
                        uncached_input_tokens * input_cost_per_1M
                        + cached_input_tokens * cached_input_rate
                    )
                    / 1_000_000,
                    6,
                )
            completion_cost = round(
                (completion_tokens / 1_000_000) * output_cost_per_1M, 6
            )
            if has_input_image_rate and isinstance(input_image_rate, (int, float)):
                raw_num_images = token_usage.get("num_images")
                if raw_num_images is None:
                    raw_num_images = token_usage.get("images_generated")
                num_images = optional_usage_count(raw_num_images) or 0
                image_cost = round(num_images * input_image_rate, 6)
                prompt_cost = round(prompt_cost + image_cost, 6)

    # Character-based pricing (TTS models)
    elif "input_per_1M_characters" in pricing:
        input_cost_per_1M_chars = pricing["input_per_1M_characters"]
        if not _nonnegative_number(input_cost_per_1M_chars):
            _warn_unknown_pricing(model_name, pricing)
        else:
            input_characters = token_usage.get("input_characters") or 0

            prompt_cost = round(
                (input_characters / 1_000_000) * input_cost_per_1M_chars, 6
            )
            completion_cost = 0.0  # TTS doesn't have completion cost

    # Per-1k-character pricing. Requires measured counts on every priced side.
    elif "input_per_1k_characters" in pricing or "output_per_1k_characters" in pricing:
        character_costs = _per_1k_character_costs(pricing, token_usage)
        if character_costs is None:
            _warn_unknown_pricing(model_name, pricing)
        else:
            prompt_cost, completion_cost = character_costs

    # Minute-based pricing (STT models). ``per_minute_audio`` is the azure alias.
    elif "input_per_minute" in pricing or "per_minute_audio" in pricing:
        if "input_per_minute" in pricing:
            cost_per_minute = pricing["input_per_minute"]
        else:
            cost_per_minute = pricing["per_minute_audio"]
        if not _nonnegative_number(cost_per_minute):
            _warn_unknown_pricing(model_name, pricing)
        else:
            # No audio duration -> $0. Do not bill token counts as minutes.
            audio_seconds = token_usage.get("audio_seconds") or 0.0
            audio_minutes = audio_seconds / 60.0
            prompt_cost = round(audio_minutes * cost_per_minute, 6)
            completion_cost = 0.0  # STT doesn't have completion cost

    # Image-based pricing (Image generation models)
    elif "per_image" in pricing or "low_quality_per_image" in pricing:
        images_generated = token_usage.get("images_generated") or 1
        quality = token_usage.get("quality") or "standard"

        # Handle quality-based pricing (gpt-image models)
        if "low_quality_per_image" in pricing:
            # Map quality names to pricing keys
            quality_map = {
                "low": "low_quality_per_image",
                "medium": "medium_quality_per_image",
                "high": "high_quality_per_image",
                # Default mappings for standard/hd
                "standard": "medium_quality_per_image",
                "hd": "high_quality_per_image",
            }
            pricing_key = quality_map.get(quality.lower(), "medium_quality_per_image")
            cost_per_image = pricing.get(
                pricing_key,
                pricing.get("medium_quality_per_image", DEFAULT_IMAGE_COST_PER_IMAGE),
            )
        else:
            # Simple per-image pricing (dall-e, imagen, flux, etc.)
            cost_per_image = pricing.get("per_image", DEFAULT_IMAGE_COST_PER_IMAGE)
            # Handle "N/A" or invalid pricing (including bool / NaN / negative)
            if not _nonnegative_number(cost_per_image):
                cost_per_image = DEFAULT_IMAGE_COST_PER_IMAGE

        total_image_cost = cost_per_image * images_generated
        prompt_cost = 0.0  # Image generation doesn't have prompt cost
        completion_cost = round(total_image_cost, 6)

    else:
        # Unknown pricing structure - log warning and return zero costs
        _warn_unknown_pricing(model_name, pricing)
    return {
        "total_cost": round(prompt_cost + completion_cost, 6),
        "prompt_cost": prompt_cost,
        "completion_cost": completion_cost,
        "pricing_source": pricing_source,
    }

import math
from typing import Any, Optional, TypeGuard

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


def _select_fallback_pricing(
    token_usage: dict, fallback_pricing: dict | None
) -> tuple[dict, str]:
    """
    Choose a fallback pricing dict based on the token_usage fields.

    Returns a ``(pricing, fallback_type)`` tuple. Mirrors the historical
    fallback selection so both the "model not found" path and the
    "unrecognized pricing" path resolve to the same conservative estimates.
    """
    if fallback_pricing:
        return fallback_pricing, "custom"
    # Automatic estimates need evidence of that unit. An explicit zero is
    # still priced normally when the catalog or caller specifies the rate.
    if token_usage.get("images_generated"):
        return DEFAULT_IMAGE_FALLBACK_PRICING, "default_image"
    if token_usage.get("input_characters"):
        return DEFAULT_TTS_FALLBACK_PRICING, "default_tts"
    if token_usage.get("audio_seconds"):
        return DEFAULT_STT_FALLBACK_PRICING, "default_stt"
    # Default to LLM token-based pricing
    return DEFAULT_FALLBACK_PRICING, "default"


def _is_nonnegative_number(value: Any) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def optional_usage_count(value: object) -> int | None:
    """Parse a reported whole count, preserving zero without manufacturing usage."""
    if not isinstance(value, (int, str, float)) or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        count = int(value)
        return count if count >= 0 and math.isfinite(count) else None
    except (ValueError, OverflowError):
        return None


def optional_audio_seconds(value: object) -> float | None:
    if not isinstance(value, (int, str, float)) or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _compute_costs(pricing: dict, token_usage: dict) -> tuple[float, float, bool]:
    """
    Compute (prompt_cost, completion_cost, recognized) for a pricing dict.

    ``recognized`` is False when the pricing dict does not match any known
    pricing shape (token/character/minute/image based). Callers use this to
    distinguish a genuine $0 from an unrecognized pricing structure.
    """
    prompt_cost = 0.0
    completion_cost = 0.0

    # Embeddings have no output-token rate. Multimodal models may additionally
    # price input images; accept either catalog spelling of that component.
    if (
        "input_per_1M_tokens" in pricing
        or "output_per_1M_tokens" in pricing
        or "input_per_image" in pricing
        or "image_input_per_image" in pricing
    ):
        input_cost_per_1M = pricing.get("input_per_1M_tokens", 0)
        output_cost_per_1M = pricing.get("output_per_1M_tokens", 0)
        if not all(
            _is_nonnegative_number(rate)
            for rate in (input_cost_per_1M, output_cost_per_1M)
        ):
            return 0.0, 0.0, False

        # Provider usage includes cache reads in prompt_tokens. Price that subset at
        # the model's cache-read rate when the catalog declares one.
        prompt_tokens = token_usage.get("prompt_tokens") or 0
        completion_tokens = token_usage.get("completion_tokens") or 0
        cached_input_tokens = min(
            max(token_usage.get("cached_input_tokens") or 0, 0), prompt_tokens
        )
        cached_input_rate = pricing.get("cached_input_per_1M_tokens")
        if cached_input_rate is not None and not _is_nonnegative_number(
            cached_input_rate
        ):
            return 0.0, 0.0, False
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
        completion_cost = round((completion_tokens / 1_000_000) * output_cost_per_1M, 6)

        # Per-image input pricing for multimodal embeddings. Titan multimodal
        # embeddings charge `input_per_image` per input image on top of any token
        # cost, so image-only requests are non-zero and mixed (text + image)
        # requests include both components. Text-only requests supply no image
        # count and are unaffected. `num_images` is the canonical key; fall back to
        # `images_generated` for callers that already report image counts that way.
        # `image_input_per_image` is an alias some vision models use for the same
        # per-image component.
        if "input_per_image" in pricing or "image_input_per_image" in pricing:
            cost_per_image = pricing.get(
                "input_per_image", pricing.get("image_input_per_image")
            )
            if not _is_nonnegative_number(cost_per_image):
                return 0.0, 0.0, False
            num_images = token_usage.get("num_images")
            if num_images is None:
                num_images = token_usage.get("images_generated") or 0
            image_cost = round(num_images * cost_per_image, 6)
            prompt_cost = round(prompt_cost + image_cost, 6)

    # Character-based pricing (TTS models)
    elif "input_per_1M_characters" in pricing:
        input_cost_per_1M_chars = pricing["input_per_1M_characters"]
        input_characters = token_usage.get("input_characters")
        if not _is_nonnegative_number(input_cost_per_1M_chars) or (
            input_cost_per_1M_chars != 0
            and not _is_nonnegative_number(input_characters)
        ):
            return 0.0, 0.0, False
        prompt_cost = round(
            ((input_characters or 0) / 1_000_000) * input_cost_per_1M_chars, 6
        )
        completion_cost = 0.0  # TTS doesn't have completion cost

    # Character rates require actual counts for every priced side. Missing
    # counts are not zero usage, and token counts are never character counts.
    elif "input_per_1k_characters" in pricing or "output_per_1k_characters" in pricing:
        costs = []
        for side in ("input", "output"):
            rate_key = f"{side}_per_1k_characters"
            if rate_key not in pricing:
                costs.append(0.0)
                continue
            rate = pricing[rate_key]
            count = token_usage.get(f"{side}_characters")
            if not _is_nonnegative_number(rate) or (
                rate != 0 and not _is_nonnegative_number(count)
            ):
                return 0.0, 0.0, False
            costs.append(round((count or 0) / 1_000 * rate, 6) if rate else 0.0)
        prompt_cost, completion_cost = costs

    # Minute-based pricing (STT models)
    # Accepts both `input_per_minute` (OpenAI whisper-1) and its
    # `per_minute_audio` alias (azure/whisper-1) for the identical price.
    elif "input_per_minute" in pricing or "per_minute_audio" in pricing:
        cost_per_minute = pricing.get("input_per_minute")
        if cost_per_minute is None:
            cost_per_minute = pricing.get("per_minute_audio")
        if not _is_nonnegative_number(cost_per_minute):
            return 0.0, 0.0, False
        audio_seconds = token_usage.get("audio_seconds", 0.0)
        if audio_seconds is None:  # explicitly reported, but unusable
            return 0.0, 0.0, False

        # Convert seconds to minutes
        audio_minutes = audio_seconds / 60.0
        prompt_cost = round(audio_minutes * cost_per_minute, 6)
        completion_cost = 0.0  # STT doesn't have completion cost

    # Image-based pricing (Image generation models)
    elif "per_image" in pricing or "low_quality_per_image" in pricing:
        images_generated = token_usage.get("images_generated", 1)
        if images_generated is None:  # do not invent one image for a rejected count
            return 0.0, 0.0, False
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
        if not _is_nonnegative_number(cost_per_image):
            return 0.0, 0.0, False

        total_image_cost = cost_per_image * images_generated
        prompt_cost = 0.0  # Image generation doesn't have prompt cost
        completion_cost = round(total_image_cost, 6)

    else:
        # Unrecognized pricing structure
        return 0.0, 0.0, False

    return prompt_cost, completion_cost, True


def calculate_total_cost(
    model_name: str,
    token_usage: dict,
    fallback_pricing: Optional[dict] = None,
    *,
    custom_endpoint: bool = False,
) -> dict:
    """
    Calculate total cost for a model inference using pricing from AVAILABLE_MODELS.

    Supports multiple pricing models:
    - LLM/Chat: Token-based pricing (input/output tokens)
    - TTS: Character-based pricing (input characters)
    - Per-1k-character: explicit input/output character counts for each priced side
    - STT: Time-based pricing (input_per_minute or per_minute_audio)

    Missing character counts and unsupported/placeholder rates use a labelled
    estimate. Token counts are never converted to character counts.

    Args:
        model_name: The model identifier (e.g., "gpt-4o", "tts-1", "whisper-1")
        token_usage: Dict with keys depending on model type:
            For LLM: {"prompt_tokens": int, "completion_tokens": int}
            For multimodal inputs: additionally {"num_images": int}
            For TTS: {"input_characters": int, "prompt_tokens": int, "completion_tokens": int}
            For STT: {"audio_seconds": float}
        fallback_pricing: Optional custom fallback pricing dict
        custom_endpoint: The caller resolved a custom endpoint, so
            fallback_pricing is that endpoint's configured rate and wins over
            a catalogue entry that only matches the endpoint's name.

    Returns:
        Dict with keys:
            - total_cost (float): Total cost in USD (rounded to 6 decimals)
            - prompt_cost (float): Input cost in USD (rounded to 6 decimals)
            - completion_cost (float): Output cost in USD (rounded to 6 decimals)
            - pricing_source (str): "available_models", "fallback", or "default".
              A genuine $0 keeps "available_models"; an unrecognized pricing
              structure now reports "fallback"/"default" so downstream can tell
              a real $0 apart from a missed one.
    """
    from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing
    from evaluations.decision_models import is_decision_model

    if is_decision_model(model_name):
        from evaluations.decision_pricing import calculate_decision_cost

        return calculate_decision_cost(model_name, token_usage)

    # Use the same values for selecting units and calculating the amount. Keep
    # an explicitly rejected image count distinct from an omitted count (the
    # latter historically defaults to one for image-generation models).
    token_usage = token_usage.copy()
    for key in (
        "input_characters",
        "output_characters",
        "images_generated",
        "num_images",
    ):
        if key in token_usage:
            token_usage[key] = optional_usage_count(token_usage[key])
    if "audio_seconds" in token_usage:
        token_usage["audio_seconds"] = optional_audio_seconds(
            token_usage["audio_seconds"]
        )

    if custom_endpoint and fallback_pricing:
        pricing = fallback_pricing
        pricing_source = "fallback"
    else:
        # Try to get pricing from available_models.py
        pricing = get_model_pricing(model_name)
        pricing_source = "available_models"

    # Fallback chain: model not found (or placeholder/non-numeric pricing).
    if pricing is None:
        pricing, fallback_type = _select_fallback_pricing(token_usage, fallback_pricing)
        logger.warning(
            f"Model '{model_name}' not found in AVAILABLE_MODELS, using fallback pricing",
            model=model_name,
            fallback_type=fallback_type,
        )
        pricing_source = "fallback" if fallback_pricing else "default"

    # Detect pricing type and calculate accordingly.
    prompt_cost, completion_cost, recognized = _compute_costs(pricing, token_usage)

    # Unrecognized pricing structure from AVAILABLE_MODELS: do NOT silently bill
    # $0 with source "available_models". Fall through to fallback pricing and
    # stamp a detectable source so downstream can distinguish a real $0.
    if not recognized and pricing_source == "available_models":
        logger.warning(
            "unrecognized_model_pricing_using_fallback",
            model=model_name,
            pricing=pricing,
        )
        pricing, fallback_type = _select_fallback_pricing(token_usage, fallback_pricing)
        pricing_source = "fallback" if fallback_pricing else "default"
        prompt_cost, completion_cost, recognized = _compute_costs(pricing, token_usage)

    # A custom fallback may itself be a placeholder or use unsupported units.
    if not recognized:
        pricing, _ = _select_fallback_pricing(token_usage, None)
        pricing_source = "default"
        prompt_cost, completion_cost, _ = _compute_costs(pricing, token_usage)

    return {
        "total_cost": round(prompt_cost + completion_cost, 6),
        "prompt_cost": prompt_cost,
        "completion_cost": completion_cost,
        "pricing_source": pricing_source,
    }

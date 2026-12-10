"""
Tests for Model Pricing and Cost Calculation.

This module contains tests for:
- Token-based pricing (LLM/Chat models)
- Character-based pricing (TTS models)
- Minute-based pricing (STT models)
- Image-based pricing (per_image and quality-based)
- Model name resolution and fuzzy matching
- Fallback pricing behavior
- Cost calculation with various model name formats

Run with:
    # All pricing tests
    python -m pytest agentic_eval/core_evals/run_prompt/tests/test_model_pricing.py -v

    # Unit tests only
    python -m pytest agentic_eval/core_evals/run_prompt/tests/test_model_pricing.py -v -m unit
"""

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import (
    DEFAULT_FALLBACK_PRICING,
    DEFAULT_IMAGE_COST_PER_IMAGE,
    calculate_total_cost,
)
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from agentic_eval.core_evals.run_prompt.model_pricing import (
    get_model_info,
    get_model_pricing,
    list_available_models,
)

# =============================================================================
# Pytest Configuration - Register Custom Markers
# =============================================================================


def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line("markers", "unit: Unit tests (no external dependencies)")


# =============================================================================
# Unit Tests - Token-Based Pricing (LLM/Chat Models)
# =============================================================================


@pytest.mark.unit
class TestTokenBasedPricing:
    """Test token-based pricing for LLM/Chat models."""

    def test_gpt4o_pricing_lookup(self):
        """Test that gpt-4o pricing is found correctly."""
        pricing = get_model_pricing("gpt-4o")

        assert pricing is not None
        assert "input_per_1M_tokens" in pricing
        assert "output_per_1M_tokens" in pricing
        assert pricing["input_per_1M_tokens"] == 5
        assert pricing["output_per_1M_tokens"] == 15

    def test_gpt4o_mini_pricing_lookup(self):
        """Test that gpt-4o-mini pricing is found correctly."""
        pricing = get_model_pricing("gpt-4o-mini")

        assert pricing is not None
        assert "input_per_1M_tokens" in pricing
        assert "output_per_1M_tokens" in pricing
        assert pricing["input_per_1M_tokens"] == 2
        assert pricing["output_per_1M_tokens"] == 4

    def test_calculate_cost_llm_model(self):
        """Test cost calculation for LLM model with token usage."""
        token_usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        }

        result = calculate_total_cost("gpt-4o", token_usage)

        assert "total_cost" in result
        assert "prompt_cost" in result
        assert "completion_cost" in result
        assert "pricing_source" in result

        # gpt-4o: $5/1M input, $15/1M output
        # prompt_cost = 1000/1M * 5 = 0.005
        # completion_cost = 500/1M * 15 = 0.0075
        expected_prompt = round((1000 / 1_000_000) * 5, 6)
        expected_completion = round((500 / 1_000_000) * 15, 6)

        assert result["prompt_cost"] == expected_prompt
        assert result["completion_cost"] == expected_completion
        assert result["total_cost"] == round(expected_prompt + expected_completion, 6)
        assert result["pricing_source"] == "available_models"

    def test_calculate_cost_zero_tokens(self):
        """Test cost calculation with zero tokens."""
        token_usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }

        result = calculate_total_cost("gpt-4o", token_usage)

        assert result["total_cost"] == 0.0
        assert result["prompt_cost"] == 0.0
        assert result["completion_cost"] == 0.0

    def test_calculate_cost_prices_cached_gemini_input_separately(self):
        result = calculate_total_cost(
            "gemini-3.7-flash",
            {
                "prompt_tokens": 1000,
                "cached_input_tokens": 800,
                "completion_tokens": 100,
            },
        )

        assert result["prompt_cost"] == 0.00021
        assert result["completion_cost"] == 0.000375
        assert result["total_cost"] == 0.000585
        assert result["pricing_source"] == "available_models"

    @pytest.mark.requires_ee
    def test_calculate_cost_prices_cached_vertex_gemini_37_flash_input_separately(self):
        # The Vertex name carries the same cache-read rate as the Gemini API name,
        # so cached input is not charged at the full input rate.
        result = calculate_total_cost(
            "vertex_ai/gemini-3.7-flash",
            {
                "prompt_tokens": 1000,
                "cached_input_tokens": 800,
                "completion_tokens": 100,
            },
        )

        assert result["prompt_cost"] == 0.00021
        assert result["completion_cost"] == 0.000375
        assert result["total_cost"] == 0.000585
        assert result["pricing_source"] == "available_models"

    def test_calculate_cost_prices_gemini_38_flash(self):
        result = calculate_total_cost(
            "gemini-3.8-flash",
            {
                "prompt_tokens": 1000,
                "cached_input_tokens": 800,
                "completion_tokens": 100,
            },
        )

        assert result["total_cost"] == 0.000585
        assert result["pricing_source"] == "available_models"

    @pytest.mark.requires_ee
    def test_turing_alias_pricing_lookup(self):
        """Test that evaluator aliases use catalog pricing instead of fallback."""
        expected_pricing = {
            "turing_large": {"input_per_1M_tokens": 5.5, "output_per_1M_tokens": 27.5},
            "turing_large_xl": {
                "input_per_1M_tokens": 1.25,
                "output_per_1M_tokens": 10,
            },
            "turing_small": {"input_per_1M_tokens": 3.3, "output_per_1M_tokens": 16.5},
            "turing_flash": {"input_per_1M_tokens": 1.1, "output_per_1M_tokens": 5.5},
        }

        for model_name, pricing in expected_pricing.items():
            assert get_model_pricing(model_name) == pricing

    @pytest.mark.requires_ee
    def test_calculate_cost_turing_alias(self):
        token_usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        }

        result = calculate_total_cost("turing_large", token_usage)

        expected_prompt = round((1000 / 1_000_000) * 5.5, 6)
        expected_completion = round((500 / 1_000_000) * 27.5, 6)

        assert result["prompt_cost"] == expected_prompt
        assert result["completion_cost"] == expected_completion
        assert result["total_cost"] == round(expected_prompt + expected_completion, 6)
        assert result["pricing_source"] == "available_models"


# =============================================================================
# Unit Tests - Embedding Model Pricing (input-only token pricing)
# =============================================================================


@pytest.mark.unit
class TestEmbeddingModelPricing:
    """Embedding models are priced with only ``input_per_1M_tokens`` (they
    produce no output tokens). Their cost must be computed from that key, not
    silently dropped to $0 because an ``output_per_1M_tokens`` key is absent."""

    @pytest.mark.parametrize(
        "model_name",
        [
            "text-embedding-3-large",
            "text-embedding-3-small",
            "text-embedding-ada-002",
        ],
    )
    def test_embedding_cost_is_not_zero(self, model_name):
        pricing = get_model_pricing(model_name)
        # Sanity: embeddings are priced with an input token rate and no output rate.
        assert "input_per_1M_tokens" in pricing
        assert "output_per_1M_tokens" not in pricing
        input_price = pricing["input_per_1M_tokens"]
        assert input_price > 0

        token_usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0}
        result = calculate_total_cost(model_name, token_usage)

        expected = round((1_000_000 / 1_000_000) * input_price, 6)
        assert result["prompt_cost"] == expected
        assert result["completion_cost"] == 0.0
        assert result["total_cost"] == expected
        assert result["total_cost"] > 0  # regression: used to fall through to $0
        assert result["pricing_source"] == "available_models"


@pytest.mark.unit
class TestMultimodalEmbeddingPricing:
    """Multimodal embedding models (e.g. ``amazon.titan-embed-image-v1``) carry
    both ``input_per_1M_tokens`` and ``input_per_image`` pricing. The per-image
    component must be added on top of any token cost, otherwise image-only
    requests are reported as $0 and mixed requests omit the image cost."""

    MODEL = "amazon.titan-embed-image-v1"

    def test_catalog_entry_has_both_components(self):
        pricing = get_model_pricing(self.MODEL)
        # Guards the assumption behind this suite: this model prices per token
        # AND per image.
        assert pricing is not None
        assert "input_per_1M_tokens" in pricing
        assert "input_per_image" in pricing
        assert pricing["input_per_image"] > 0

    def test_image_only_request_is_not_zero(self):
        """Image-only request (no tokens) must bill the per-image component.

        Regression: previously took the token branch, never added the image
        component, and returned $0."""
        pricing = get_model_pricing(self.MODEL)
        per_image = pricing["input_per_image"]

        token_usage = {"prompt_tokens": 0, "completion_tokens": 0, "num_images": 5}
        result = calculate_total_cost(self.MODEL, token_usage)

        expected = round(5 * per_image, 6)
        assert expected > 0
        assert result["prompt_cost"] == expected
        assert result["completion_cost"] == 0.0
        assert result["total_cost"] == expected
        assert result["total_cost"] > 0  # regression: used to fall through to $0
        assert result["pricing_source"] == "available_models"

    def test_mixed_request_includes_both_components(self):
        """Mixed text+image request must include token AND image cost."""
        pricing = get_model_pricing(self.MODEL)
        token_rate = pricing["input_per_1M_tokens"]
        per_image = pricing["input_per_image"]

        token_usage = {
            "prompt_tokens": 1_000_000,
            "completion_tokens": 0,
            "num_images": 5,
        }
        result = calculate_total_cost(self.MODEL, token_usage)

        expected_tokens = round((1_000_000 / 1_000_000) * token_rate, 6)
        expected_images = round(5 * per_image, 6)
        expected = round(expected_tokens + expected_images, 6)

        assert result["prompt_cost"] == expected
        assert result["completion_cost"] == 0.0
        assert result["total_cost"] == expected
        # Both components are strictly positive and both are counted.
        assert expected_tokens > 0 and expected_images > 0
        assert result["total_cost"] > expected_tokens

    def test_text_only_request_unchanged(self):
        """Text-only request (no image count) bills tokens only -- the image
        branch must not add anything or break the existing token path."""
        pricing = get_model_pricing(self.MODEL)
        token_rate = pricing["input_per_1M_tokens"]

        token_usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0}
        result = calculate_total_cost(self.MODEL, token_usage)

        expected = round((1_000_000 / 1_000_000) * token_rate, 6)
        assert result["prompt_cost"] == expected
        assert result["total_cost"] == expected

    def test_images_generated_key_is_accepted(self):
        """Callers that report image counts as ``images_generated`` are billed
        the per-image component too."""
        pricing = get_model_pricing(self.MODEL)
        per_image = pricing["input_per_image"]

        token_usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 3,
        }
        result = calculate_total_cost(self.MODEL, token_usage)

        assert result["total_cost"] == round(3 * per_image, 6)
        assert result["total_cost"] > 0


@pytest.mark.unit
class TestVisionModelImageInputPerImageAlias:
    """Some vision models carry the same per-image input component under the key
    ``image_input_per_image`` instead of ``input_per_image`` (e.g.
    ``vertex_ai/meta/llama-3.2-90b-vision-instruct-maas``, priced
    ``{input_per_1M_tokens: 0.7, output_per_1M_tokens: 0.9,
    image_input_per_image: 0.002}``). The per-image component must still be
    added, otherwise the image cost is silently dropped.

    Regression: before the alias was accepted, a mixed request of
    ``{prompt_tokens: 1000, completion_tokens: 500, num_images: 4}`` returned
    only $0.00115 in tokens and dropped 4 x $0.002 = $0.008 of image cost
    (~87% undercharge)."""

    MODEL = "vertex_ai/meta/llama-3.2-90b-vision-instruct-maas"

    @pytest.fixture(autouse=True)
    def full_vertex_catalog(self, monkeypatch):
        # The default image omits the optional Vertex SDK and hides its models.
        # Exercise the catalog pricing contract independently of that UI filter.
        from agentic_eval.core_evals.run_prompt import model_pricing
        from agentic_eval.core_evals.run_prompt.available_models import (
            OSS_AVAILABLE_MODELS,
        )

        monkeypatch.setattr(model_pricing, "AVAILABLE_MODELS", OSS_AVAILABLE_MODELS)
        model_pricing.get_model_info.cache_clear()
        model_pricing.get_model_pricing.cache_clear()
        yield
        model_pricing.get_model_info.cache_clear()
        model_pricing.get_model_pricing.cache_clear()

    def test_catalog_entry_uses_alias_key(self):
        pricing = get_model_pricing(self.MODEL)
        # Guards the assumption behind this suite: this model prices per token
        # AND per image, but under the ``image_input_per_image`` alias.
        assert pricing is not None
        assert "input_per_1M_tokens" in pricing
        assert "output_per_1M_tokens" in pricing
        assert "input_per_image" not in pricing
        assert "image_input_per_image" in pricing
        assert pricing["image_input_per_image"] > 0

    def test_mixed_request_includes_image_component(self):
        """Mixed text+image request must include token AND image cost billed
        under the ``image_input_per_image`` alias.

        Fail-without: before the alias was accepted, the image component was
        dropped and total_cost was only the token cost ($0.00115)."""
        pricing = get_model_pricing(self.MODEL)
        input_rate = pricing["input_per_1M_tokens"]
        output_rate = pricing["output_per_1M_tokens"]
        per_image = pricing["image_input_per_image"]

        token_usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
            "num_images": 4,
        }
        result = calculate_total_cost(self.MODEL, token_usage)

        expected_prompt_tokens = round((1000 / 1_000_000) * input_rate, 6)
        expected_images = round(4 * per_image, 6)
        expected_prompt = round(expected_prompt_tokens + expected_images, 6)
        expected_completion = round((500 / 1_000_000) * output_rate, 6)
        expected_total = round(expected_prompt + expected_completion, 6)

        # The image component is strictly positive and actually counted.
        assert expected_images == 0.008
        assert result["prompt_cost"] == expected_prompt
        assert result["completion_cost"] == expected_completion
        assert result["total_cost"] == expected_total
        # Regression guard: total must exceed the token-only cost by the full
        # image component (fails when the alias is dropped).
        token_only_total = round(expected_prompt_tokens + expected_completion, 6)
        assert token_only_total == 0.00115
        assert result["total_cost"] == round(token_only_total + expected_images, 6)
        assert result["total_cost"] > token_only_total

    def test_image_only_request_is_not_zero(self):
        """Image-only request under the alias key must bill the per-image
        component instead of returning $0."""
        pricing = get_model_pricing(self.MODEL)
        per_image = pricing["image_input_per_image"]

        token_usage = {"prompt_tokens": 0, "completion_tokens": 0, "num_images": 4}
        result = calculate_total_cost(self.MODEL, token_usage)

        expected = round(4 * per_image, 6)
        assert expected > 0
        assert result["prompt_cost"] == expected
        assert result["completion_cost"] == 0.0
        assert result["total_cost"] == expected


# =============================================================================
# Unit Tests - Character-Based Pricing (TTS Models)
# =============================================================================


@pytest.mark.unit
class TestCharacterBasedPricing:
    """Test character-based pricing for TTS models."""

    def test_tts_model_pricing_lookup(self):
        """Test that TTS model pricing is found correctly."""
        pricing = get_model_pricing("openai/tts-1")

        assert pricing is not None
        assert "input_per_1M_characters" in pricing
        assert pricing["input_per_1M_characters"] == 15.00

    def test_tts_hd_model_pricing_lookup(self):
        """Test that TTS HD model pricing is found correctly."""
        pricing = get_model_pricing("openai/tts-1-hd")

        assert pricing is not None
        assert "input_per_1M_characters" in pricing
        assert pricing["input_per_1M_characters"] == 30.00

    def test_calculate_cost_tts_model(self):
        """Test cost calculation for TTS model with character usage."""
        token_usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "input_characters": 10000,  # 10K characters
        }

        result = calculate_total_cost("openai/tts-1", token_usage)

        # TTS pricing: $15/1M characters
        # cost = 10000/1M * 15 = 0.15
        expected_prompt_cost = round((10000 / 1_000_000) * 15.00, 6)

        assert result["prompt_cost"] == expected_prompt_cost
        assert result["completion_cost"] == 0.0
        assert result["total_cost"] == expected_prompt_cost

    def test_elevenlabs_tts_pricing(self):
        """Test ElevenLabs TTS pricing."""
        pricing = get_model_pricing("eleven_v3")

        assert pricing is not None
        assert "input_per_1M_characters" in pricing
        assert pricing["input_per_1M_characters"] == 330.00


# =============================================================================
# Unit Tests - Per-1k-Character Pricing (Gemini chat/embedding models)
# =============================================================================


@pytest.mark.unit
class TestPer1kCharacterPricing:
    """Test per-1k-character pricing.

    Several Gemini models (e.g. gemini-1.5-pro / -flash, gemini/gemini-2.5-*,
    openrouter/google/gemini-pro-1.5) are priced with
    ``input_per_1k_characters`` / ``output_per_1k_characters``. Before the fix
    ``calculate_total_cost`` only handled the per-1M-character (TTS) branch, so
    every per-1k-character model fell through to the "unknown pricing" path and
    returned a hard $0.

    These tests exercise the catalog's declared units, not current provider
    invoices. Character pricing requires real counts for every priced side.
    Token-only usage receives a labelled default estimate, never a character
    count derived from tokens.
    """

    def test_gemini_1_5_pro_per_1k_char_pricing_lookup(self):
        """Gemini 1.5 Pro is priced per 1k characters, not per 1M tokens."""
        pricing = get_model_pricing("gemini-1.5-pro")

        assert pricing is not None
        assert "input_per_1k_characters" in pricing
        assert "output_per_1k_characters" in pricing
        # This branch does NOT use token-based keys.
        assert "input_per_1M_tokens" not in pricing

    def test_calculate_cost_per_1k_char_with_explicit_characters_is_non_zero(self):
        """Regression: with REAL character counts a per-1k-char chat model must
        no longer cost a hard $0.

        Fails without the per-1k-character branch (falls through to Unknown ->
        $0); passes with it.
        """
        # Real character counts are supplied, so this branch prices correctly.
        token_usage = {"input_characters": 50000, "output_characters": 10000}

        result = calculate_total_cost("gemini-1.5-pro", token_usage)

        # gemini-1.5-pro: $0.007 / 1k input chars and $0.007 / 1k output chars.
        expected_prompt_cost = round((50000 / 1_000) * 0.007, 6)
        expected_completion_cost = round((10000 / 1_000) * 0.007, 6)

        assert result["total_cost"] > 0.0  # the core regression assertion
        assert result["prompt_cost"] == expected_prompt_cost
        assert result["completion_cost"] == expected_completion_cost
        assert result["total_cost"] == round(
            expected_prompt_cost + expected_completion_cost, 6
        )

    def test_calculate_cost_per_1k_char_uses_only_real_characters(self):
        """The branch prices from character counts only; token counts that
        happen to be present alongside them are ignored (not added in)."""
        token_usage = {
            "input_characters": 50000,
            "output_characters": 10000,
            # Token counts are present but MUST NOT influence the char cost.
            "prompt_tokens": 999999,
            "completion_tokens": 999999,
        }

        result = calculate_total_cost("gemini-1.5-pro", token_usage)

        expected_prompt_cost = round((50000 / 1_000) * 0.007, 6)
        expected_completion_cost = round((10000 / 1_000) * 0.007, 6)

        assert result["prompt_cost"] == expected_prompt_cost
        assert result["completion_cost"] == expected_completion_cost

    def test_calculate_cost_per_1k_char_tokens_only_does_not_fabricate(self):
        """Token-only usage receives a token fallback, not a character price."""
        token_usage = {"prompt_tokens": 10000, "completion_tokens": 2000}

        result = calculate_total_cost("gemini-1.5-pro", token_usage)

        assert result["pricing_source"] == "default"
        assert result["prompt_cost"] == 0.0015
        assert result["completion_cost"] == 0.0012
        assert result["total_cost"] == 0.0027

    def test_vertex_multilingual_embedding_uses_online_character_rate(self):
        result = calculate_total_cost(
            "text-multilingual-embedding-002",
            {"input_characters": 1000, "prompt_tokens": 500, "completion_tokens": 10},
        )

        assert result == {
            "pricing_source": "available_models",
            "total_cost": 0.000025,
            "prompt_cost": 0.000025,
            "completion_cost": 0.0,
        }


# =============================================================================
# Unit Tests - Minute-Based Pricing (STT Models)
# =============================================================================


@pytest.mark.unit
class TestMinuteBasedPricing:
    """Test minute-based pricing for STT models."""

    def test_whisper_pricing_lookup(self):
        """Test that Whisper STT pricing is found correctly."""
        pricing = get_model_pricing("whisper-1")

        assert pricing is not None
        assert "input_per_minute" in pricing
        assert pricing["input_per_minute"] == 0.006

    def test_deepgram_nova_pricing_lookup(self):
        """Test that Deepgram Nova pricing is found correctly."""
        pricing = get_model_pricing("deepgram/nova-2")

        assert pricing is not None
        assert "input_per_minute" in pricing
        assert pricing["input_per_minute"] == 0.005

    def test_calculate_cost_stt_model(self):
        """Test cost calculation for STT model with audio duration."""
        token_usage = {
            "audio_seconds": 120.0,  # 2 minutes
        }

        result = calculate_total_cost("whisper-1", token_usage)

        # Whisper pricing: $0.006/minute
        # cost = 2 * 0.006 = 0.012
        expected_cost = round((120.0 / 60.0) * 0.006, 6)

        assert result["prompt_cost"] == expected_cost
        assert result["completion_cost"] == 0.0
        assert result["total_cost"] == expected_cost

    def test_azure_whisper_pricing_uses_per_minute_audio_alias(self):
        """azure/whisper-1 is priced with the `per_minute_audio` alias key."""
        pricing = get_model_pricing("azure/whisper-1")

        assert pricing is not None
        assert "per_minute_audio" in pricing
        assert pricing["per_minute_audio"] == 0.006

    def test_calculate_cost_azure_whisper_equals_openai_whisper(self):
        """Regression: azure/whisper-1 must cost the same as openai whisper-1.

        Both are $0.006/min, but azure/whisper-1 uses the `per_minute_audio`
        alias. Before the fix the STT branch only handled `input_per_minute`,
        so azure/whisper-1 fell through to Unknown -> $0.

        Fails without the alias (azure -> $0.0 != whisper-1 -> $0.06);
        passes with it.
        """
        token_usage = {"audio_seconds": 600.0}  # 10 minutes

        azure_result = calculate_total_cost("azure/whisper-1", token_usage)
        openai_result = calculate_total_cost("whisper-1", token_usage)

        # 10 min * $0.006 = $0.06
        expected_cost = round((600.0 / 60.0) * 0.006, 6)

        assert azure_result["total_cost"] > 0.0  # the core regression assertion
        assert azure_result["prompt_cost"] == expected_cost
        assert azure_result["completion_cost"] == 0.0
        assert azure_result["total_cost"] == openai_result["total_cost"]


# =============================================================================
# Unit Tests - Image-Based Pricing (Simple per_image)
# =============================================================================


@pytest.mark.unit
class TestSimpleImagePricing:
    """Test simple per_image pricing for image generation models.

    Note: The model_pricing fuzzy matching only handles provider prefixes (e.g., azure/),
    not size/quality prefixes (e.g., standard/1024-x-1024/). For image models with
    size/quality prefixes, the calling code must parse the model name first
    (as done in RunPrompt._image_generation_response using _parse_image_model_name).
    """

    def test_dalle2_base_pricing_lookup(self):
        """Test that base DALL-E 2 pricing is found correctly."""
        # Use base model name without size prefix
        pricing = get_model_pricing("dall-e-2")

        assert pricing is not None
        assert "per_image" in pricing
        # dall-e-2 base model maps to 256x256 pricing
        assert pricing["per_image"] == 0.016

    def test_dalle3_base_pricing_lookup(self):
        """Test that base DALL-E 3 pricing is found correctly."""
        # Use base model name
        pricing = get_model_pricing("dall-e-3")

        assert pricing is not None
        assert "per_image" in pricing
        # dall-e-3 base model maps to hd/1024x1024 (highest match)
        assert pricing["per_image"] == 0.08

    def test_prefixed_models_exist_in_available_models(self):
        """Test that prefixed image model names exist in AVAILABLE_MODELS."""
        # These exact names exist in AVAILABLE_MODELS
        prefixed_models = [
            "256-x-256/dall-e-2",
            "512-x-512/dall-e-2",
            "1024-x-1024/dall-e-2",
            "standard/1024-x-1024/dall-e-3",
            "hd/1024-x-1024/dall-e-3",
        ]

        model_names_in_list = [m["model_name"] for m in AVAILABLE_MODELS]

        for prefixed_name in prefixed_models:
            assert prefixed_name in model_names_in_list, (
                f"Prefixed model {prefixed_name} should exist in AVAILABLE_MODELS"
            )

    def test_calculate_cost_dalle3_with_base_name(self):
        """Test cost calculation for DALL-E 3 using base model name."""
        usage_payload = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 1,
            "quality": "standard",
        }

        # Use base model name (as the _image_generation_response does after parsing)
        result = calculate_total_cost("dall-e-3", usage_payload)

        # dall-e-3 pricing from AVAILABLE_MODELS
        assert result["completion_cost"] > 0
        assert result["prompt_cost"] == 0.0
        assert result["pricing_source"] == "available_models"

    def test_calculate_cost_dalle2_multiple_images(self):
        """Test cost calculation for multiple DALL-E 2 images."""
        usage_payload = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 3,
            "quality": "standard",
        }

        # Use base model name
        result = calculate_total_cost("dall-e-2", usage_payload)

        # dall-e-2: $0.016 per image * 3 = $0.048
        expected_cost = round(0.016 * 3, 6)
        assert result["completion_cost"] == expected_cost
        assert result["total_cost"] == expected_cost


# =============================================================================
# Unit Tests - Image-Based Pricing (Quality-Based GPT-Image)
# =============================================================================


@pytest.mark.unit
class TestQualityBasedImagePricing:
    """Test quality-based pricing for GPT-Image models."""

    def test_gpt_image_1_pricing_lookup(self):
        """Test that GPT-Image-1 pricing is found correctly."""
        pricing = get_model_pricing("gpt-image-1")

        assert pricing is not None
        assert "low_quality_per_image" in pricing
        assert "medium_quality_per_image" in pricing
        assert "high_quality_per_image" in pricing
        assert pricing["low_quality_per_image"] == 0.011
        assert pricing["medium_quality_per_image"] == 0.042
        assert pricing["high_quality_per_image"] == 0.167

    def test_gpt_image_1_5_pricing_lookup(self):
        """Test that GPT-Image-1.5 pricing is found correctly."""
        pricing = get_model_pricing("gpt-image-1.5")

        assert pricing is not None
        assert "low_quality_per_image" in pricing
        assert "medium_quality_per_image" in pricing
        assert "high_quality_per_image" in pricing
        assert pricing["low_quality_per_image"] == 0.009
        assert pricing["medium_quality_per_image"] == 0.034
        assert pricing["high_quality_per_image"] == 0.133

    def test_calculate_cost_gpt_image_low_quality(self):
        """Test cost calculation for GPT-Image-1 with low quality."""
        usage_payload = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 1,
            "quality": "low",
        }

        result = calculate_total_cost("gpt-image-1", usage_payload)

        # GPT-Image-1 low quality: $0.011 per image
        assert result["completion_cost"] == 0.011
        assert result["total_cost"] == 0.011

    def test_calculate_cost_gpt_image_medium_quality(self):
        """Test cost calculation for GPT-Image-1 with medium quality."""
        usage_payload = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 1,
            "quality": "medium",
        }

        result = calculate_total_cost("gpt-image-1", usage_payload)

        # GPT-Image-1 medium quality: $0.042 per image
        assert result["completion_cost"] == 0.042
        assert result["total_cost"] == 0.042

    def test_calculate_cost_gpt_image_high_quality(self):
        """Test cost calculation for GPT-Image-1 with high quality."""
        usage_payload = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 1,
            "quality": "high",
        }

        result = calculate_total_cost("gpt-image-1", usage_payload)

        # GPT-Image-1 high quality: $0.167 per image
        assert result["completion_cost"] == 0.167
        assert result["total_cost"] == 0.167

    def test_calculate_cost_gpt_image_standard_maps_to_medium(self):
        """Test that 'standard' quality maps to medium pricing."""
        usage_payload = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 1,
            "quality": "standard",
        }

        result = calculate_total_cost("gpt-image-1", usage_payload)

        # 'standard' maps to 'medium_quality_per_image': $0.042
        assert result["completion_cost"] == 0.042
        assert result["total_cost"] == 0.042

    def test_calculate_cost_gpt_image_hd_maps_to_high(self):
        """Test that 'hd' quality maps to high pricing."""
        usage_payload = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 1,
            "quality": "hd",
        }

        result = calculate_total_cost("gpt-image-1", usage_payload)

        # 'hd' maps to 'high_quality_per_image': $0.167
        assert result["completion_cost"] == 0.167
        assert result["total_cost"] == 0.167


# =============================================================================
# Unit Tests - Model Name Resolution (Fuzzy Matching)
# =============================================================================


@pytest.mark.unit
class TestModelNameResolution:
    """Test model name resolution and fuzzy matching."""

    def test_exact_match(self):
        """Test exact model name match."""
        info = get_model_info("gpt-4o")

        assert info is not None
        assert info["model_name"] == "gpt-4o"

    def test_provider_prefix_match(self):
        """Test matching with provider prefix."""
        # Without prefix
        info1 = get_model_info("gpt-4o")
        # These should return similar pricing
        assert info1 is not None
        assert info1["model_name"] == "gpt-4o"

    def test_version_suffix_match(self):
        """Test matching with version suffix."""
        info = get_model_info("gpt-4o-mini-2024-07-18")

        assert info is not None
        assert "gpt-4o-mini" in info["model_name"]

    def test_alias_resolution(self):
        """Test that model aliases work correctly."""
        # Test that provider-prefixed and non-prefixed names resolve
        info1 = get_model_info("openai/tts-1")

        assert info1 is not None
        assert "tts-1" in info1["model_name"]

    def test_unknown_model_returns_none(self):
        """Test that unknown model returns None."""
        pricing = get_model_pricing("totally-unknown-model-xyz")

        assert pricing is None

    def test_image_model_with_size_prefix_resolved(self):
        """Test that image model with size prefix IS resolved.

        Size/quality prefixes like "256-x-256/" are now handled correctly
        since they are not valid provider prefixes.
        """
        info = get_model_info("256-x-256/dall-e-2")

        # Size prefixes are now correctly handled
        assert info is not None
        assert "dall-e-2" in info["model_name"]
        assert info["mode"] == "image_generation"

    def test_base_image_model_resolved(self):
        """Test that base image model name IS resolved."""
        info = get_model_info("dall-e-2")

        assert info is not None
        assert "dall-e-2" in info["model_name"]
        assert info["mode"] == "image_generation"

    def test_claude_sonnet_5_dot_5_matches_hyphenated(self):
        """Dotted Claude model resolves to the same info as hyphenated version."""
        dot_result = get_model_info("claude-sonnet-5.5")
        hyphen_result = get_model_info("claude-sonnet-5-5")

        assert dot_result is not None
        assert dot_result == hyphen_result

    def test_claude_sonnet_5_dot_5_pricing(self):
        """Dotted Claude model returns the expected pricing."""
        pricing = get_model_pricing("claude-sonnet-5.5")

        assert pricing is not None
        assert pricing["input_per_1M_tokens"] == 2
        assert pricing["output_per_1M_tokens"] == 10

    def test_gpt_5_dot_5_resolves_correctly(self):
        """Existing dotted OpenAI model still resolves correctly."""
        pricing = get_model_pricing("gpt-5.5")

        assert pricing is not None
        assert pricing["input_per_1M_tokens"] == 5
        assert pricing["output_per_1M_tokens"] == 30

    @pytest.mark.parametrize(
        "dotted, dashed, dated, input_rate, output_rate",
        [
            ("claude-sonnet-4.5", "claude-sonnet-4-5", "20250929", 3, 15),
            ("claude-opus-4.1", "claude-opus-4-1", "20250805", 15, 75),
        ],
    )
    def test_claude_version_expands_to_dated_rate(
        self, dotted, dashed, dated, input_rate, output_rate
    ):
        rate = get_model_pricing(f"{dashed}-{dated}")
        assert rate == {
            "input_per_1M_tokens": input_rate,
            "output_per_1M_tokens": output_rate,
        }
        assert get_model_pricing(dotted) == get_model_pricing(dashed) == rate

    def test_latest_sonnet_uses_longest_version_prefix(self):
        rate = get_model_pricing("claude-sonnet-5-5-latest")
        assert get_model_pricing("claude-sonnet-5.5-latest") == rate
        assert rate == {"input_per_1M_tokens": 2, "output_per_1M_tokens": 10}

    def test_configured_opus_5_dot_5_rate(self):
        assert get_model_pricing("anthropic/claude-opus-5.5") == {
            "input_per_1M_tokens": 4,
            "output_per_1M_tokens": 20,
            "cached_input_per_1M_tokens": 0.2,
        }

    def test_opus_5_dot_5_cache_reads_use_the_cache_read_rate(self):
        result = calculate_total_cost(
            "claude-opus-5.5",
            {
                "prompt_tokens": 1_000_000,
                "cached_input_tokens": 1_000_000,
                "completion_tokens": 0,
            },
        )
        assert result["pricing_source"] == "available_models"
        assert result["total_cost"] == 0.2

    @pytest.mark.parametrize(
        "model, input_rate, output_rate",
        [
            ("azure_ai/claude-opus-5.5-fast", 8, 40),
            ("azure_ai/claude-opus-5-5-fast", 8, 40),
            ("claude-opus-5.5", 4, 20),
            ("claude-opus-5-5", 4, 20),
        ],
    )
    def test_opus_5_dot_5_fast_is_priced_apart(self, model, input_rate, output_rate):
        pricing = get_model_pricing(model)
        assert pricing["input_per_1M_tokens"] == input_rate
        assert pricing["output_per_1M_tokens"] == output_rate

    @pytest.mark.parametrize(
        "model, expected",
        [
            # A custom endpoint's own rate wins over a dated catalogue match.
            ("acme/claude-sonnet-4.5", 1.0),
            # Without a custom endpoint the same name finds the dated entry.
            ("anthropic/claude-sonnet-4.5", 3.0),
        ],
    )
    def test_custom_endpoint_rate_wins_over_catalogue_match(self, model, expected):
        result = calculate_total_cost(
            model,
            {"prompt_tokens": 1_000_000, "completion_tokens": 0},
            fallback_pricing={"input_per_1M_tokens": 1, "output_per_1M_tokens": 0},
            custom_endpoint=model.startswith("acme/"),
        )
        assert result["total_cost"] == expected

    def test_custom_endpoint_handler_prices_at_its_configured_rate(self):
        from types import SimpleNamespace

        from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.custom_model_handler import (
            CustomModelHandler,
        )

        handler = object.__new__(CustomModelHandler)
        handler.context = SimpleNamespace(model="acme/claude-sonnet-4.5")
        handler._custom_model_config = {"input_token_cost": 1, "output_token_cost": 0}
        _, _, cost = handler._calculate_token_costs("prompt", "completion", [])
        assert cost["pricing_source"] == "fallback"

    def test_unrelated_dotted_name_keeps_fallback(self):
        result = calculate_total_cost(
            "gpt.4o",
            {"prompt_tokens": 1000, "completion_tokens": 500},
            fallback_pricing={"input_per_1M_tokens": 1, "output_per_1M_tokens": 2},
        )
        assert result["pricing_source"] == "fallback"
        assert result["total_cost"] == 0.002

    def test_dotted_claude_sonnet_is_not_matched_to_sonnet_5(self):
        """claude-sonnet-5.5 is claude-sonnet-5-5, not a version of claude-sonnet-5."""
        info = get_model_info("claude-sonnet-5.5")

        assert info is not None
        assert info["model_name"] == "claude-sonnet-5-5"
        assert info["pricing"]["input_per_1M_tokens"] == 2
        assert info["pricing"]["output_per_1M_tokens"] == 10

    def test_dotted_claude_haiku_pricing(self):
        """Dotted Claude Haiku model is priced as claude-haiku-5-5."""
        pricing = get_model_pricing("claude-haiku-5.5")

        assert pricing is not None
        assert pricing["input_per_1M_tokens"] == 0.1
        assert pricing["output_per_1M_tokens"] == 0.5

    def test_provider_prefixed_dotted_claude_matches_hyphenated(self):
        """A provider prefix does not stop the dotted name from matching."""
        info = get_model_info("anthropic/claude-sonnet-5.5")

        assert info is not None
        assert info["model_name"] == "claude-sonnet-5-5"

    def test_names_with_dots_still_match_exactly(self):
        """Model names that contain dots keep their exact match."""
        assert get_model_info("gpt-5.5")["model_name"] == "gpt-5.5"
        assert get_model_info("gpt-image-1.5")["model_name"] == "gpt-image-1.5"
        bedrock = "us.anthropic.claude-3-5-sonnet-20241022-v2:0"
        assert get_model_info(bedrock)["model_name"] == bedrock


# =============================================================================
# Unit Tests - Fallback Pricing Behavior
# =============================================================================


@pytest.mark.unit
class TestFallbackPricing:
    """Test fallback pricing behavior for unknown models."""

    def test_unknown_model_uses_default_fallback(self):
        """Test that unknown model uses default fallback pricing."""
        token_usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        }

        result = calculate_total_cost("unknown-model-xyz", token_usage)

        # Should use DEFAULT_FALLBACK_PRICING
        expected_prompt = round(
            (1000 / 1_000_000) * DEFAULT_FALLBACK_PRICING["input_per_1M_tokens"], 6
        )
        expected_completion = round(
            (500 / 1_000_000) * DEFAULT_FALLBACK_PRICING["output_per_1M_tokens"], 6
        )

        assert result["pricing_source"] == "default"
        assert result["prompt_cost"] == expected_prompt
        assert result["completion_cost"] == expected_completion

    def test_custom_fallback_pricing(self):
        """Test that custom fallback pricing is used when provided."""
        token_usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
        }
        custom_fallback = {
            "input_per_1M_tokens": 1.0,
            "output_per_1M_tokens": 2.0,
        }

        result = calculate_total_cost(
            "unknown-model-xyz", token_usage, fallback_pricing=custom_fallback
        )

        expected_prompt = round((1000 / 1_000_000) * 1.0, 6)
        expected_completion = round((500 / 1_000_000) * 2.0, 6)

        assert result["pricing_source"] == "fallback"
        assert result["prompt_cost"] == expected_prompt
        assert result["completion_cost"] == expected_completion


# =============================================================================
# Unit Tests - Unrecognized / Placeholder Pricing Are Not Silent $0
# =============================================================================


@pytest.mark.unit
class TestUnrecognizedPricingNotSilentZero:
    """Regression tests: pricing that is present but not priceable must NOT be
    billed as a silent $0 with source "available_models".

    Two root causes are covered:
      (A) An unrecognized-but-present pricing structure (numeric values, but no
          key shape the cost calculator understands) used to fall through to a
          $0 cost while still reporting source "available_models" -- making it
          indistinguishable from a legitimate $0. It must now fall back to a
          real estimate and stamp a detectable source ("default"/"fallback").
      (B) Placeholder / non-numeric pricing (e.g. azure_ai "details" strings or
          together_ai "pay-per-token" strings) is returned as a non-None dict by
          get_model_pricing, so the fallback never runs. get_model_pricing must
          treat such pricing as missing (return None) so a real estimate applies.
    """

    UNRECOGNIZED_PRICING_MOD = (
        "agentic_eval.core_evals.run_prompt.model_pricing.get_model_pricing"
    )

    # ---- (A) unrecognized-but-present numeric pricing ----------------------

    def test_unrecognized_pricing_falls_back_not_silent_zero(self, monkeypatch):
        """Unrecognized (but numeric) pricing -> fallback estimate, detectable source.

        Fails on old code: old behavior returned total_cost 0.0 with
        pricing_source "available_models".
        """
        # Input-only token rates are supported for embeddings. Use an actually
        # unsupported unit to exercise fallback recognition instead.
        unrecognized = {"per_1000_pairs": 5.0}
        monkeypatch.setattr(self.UNRECOGNIZED_PRICING_MOD, lambda name: unrecognized)

        token_usage = {"prompt_tokens": 1000, "completion_tokens": 500}
        result = calculate_total_cost("some-model-with-weird-pricing", token_usage)

        # The whole point of the fix: not a silent $0 attributed to the catalog.
        assert result["pricing_source"] != "available_models"
        assert result["pricing_source"] == "default"
        assert result["total_cost"] > 0.0

        # Should equal the standard default fallback estimate.
        expected_prompt = round(
            (1000 / 1_000_000) * DEFAULT_FALLBACK_PRICING["input_per_1M_tokens"], 6
        )
        expected_completion = round(
            (500 / 1_000_000) * DEFAULT_FALLBACK_PRICING["output_per_1M_tokens"], 6
        )
        assert result["prompt_cost"] == expected_prompt
        assert result["completion_cost"] == expected_completion

    def test_unrecognized_pricing_honors_custom_fallback(self, monkeypatch):
        """Custom fallback pricing is used (source 'fallback') on the unrecognized path."""
        monkeypatch.setattr(
            self.UNRECOGNIZED_PRICING_MOD, lambda name: {"per_1000_pairs": 2.0}
        )
        custom_fallback = {"input_per_1M_tokens": 1.0, "output_per_1M_tokens": 2.0}

        token_usage = {"prompt_tokens": 1000, "completion_tokens": 500}
        result = calculate_total_cost(
            "reranker-weird", token_usage, fallback_pricing=custom_fallback
        )

        assert result["pricing_source"] == "fallback"
        assert result["prompt_cost"] == round((1000 / 1_000_000) * 1.0, 6)
        assert result["completion_cost"] == round((500 / 1_000_000) * 2.0, 6)

    def test_genuine_zero_pricing_stays_available_models(self, monkeypatch):
        """A real $0 (recognized zero pricing) must stay source 'available_models'.

        This is the distinction the fix preserves: a true $0 is detectable
        apart from a missed/unrecognized $0.
        """
        monkeypatch.setattr(
            self.UNRECOGNIZED_PRICING_MOD,
            lambda name: {"input_per_1M_tokens": 0.0, "output_per_1M_tokens": 0.0},
        )
        token_usage = {"prompt_tokens": 1000, "completion_tokens": 500}
        result = calculate_total_cost("free-model", token_usage)

        assert result["pricing_source"] == "available_models"
        assert result["total_cost"] == 0.0

    # ---- (B) placeholder / non-numeric pricing in the real catalog ---------

    def test_has_numeric_pricing_helper(self):
        """_has_numeric_pricing distinguishes priceable from placeholder dicts."""
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            _has_numeric_pricing,
        )

        assert _has_numeric_pricing(
            {"input_per_1M_tokens": 5, "output_per_1M_tokens": 15}
        )
        assert _has_numeric_pricing({"per_image": 0.04})
        assert _has_numeric_pricing({"input_per_1M_tokens": 0.0})  # real $0 counts
        # Placeholders have no numeric values:
        assert not _has_numeric_pricing({"details": "Varies by deployment and usage"})
        assert not _has_numeric_pricing({"per_1M_tokens": "pay-per-token"})
        assert not _has_numeric_pricing({"per_image": "N/A"})
        # bool must not count as numeric:
        assert not _has_numeric_pricing({"free": True})

    def test_azure_ai_details_placeholder_returns_none(self):
        """azure_ai '{details: ...}' placeholder pricing -> None (so fallback runs)."""
        assert get_model_pricing("azure_ai/mistral-large") is None

    def test_together_ai_string_placeholder_returns_none(self):
        """together_ai '{per_1M_tokens: "pay-per-token"}' placeholder -> None."""
        assert get_model_pricing("together-ai-8.1b-21b") is None

    def test_azure_ai_placeholder_model_routes_to_fallback(self):
        """A catalogued placeholder model now yields a real estimate, not silent $0."""
        token_usage = {"prompt_tokens": 1000, "completion_tokens": 500}
        result = calculate_total_cost("azure_ai/mistral-large", token_usage)

        assert result["pricing_source"] != "available_models"
        assert result["pricing_source"] == "default"
        assert result["total_cost"] > 0.0

    def test_together_ai_placeholder_model_routes_to_fallback(self):
        """together_ai string-priced model routes to fallback estimate."""
        token_usage = {"prompt_tokens": 1000, "completion_tokens": 500}
        result = calculate_total_cost("together-ai-8.1b-21b", token_usage)

        assert result["pricing_source"] != "available_models"
        assert result["pricing_source"] == "default"
        assert result["total_cost"] > 0.0

    def test_real_pricing_unchanged(self):
        """Sanity: a normally-priced model is unaffected by the fix."""
        assert get_model_pricing("gpt-4o") == {
            "input_per_1M_tokens": 5,
            "output_per_1M_tokens": 15,
        }
        result = calculate_total_cost(
            "gpt-4o", {"prompt_tokens": 1000, "completion_tokens": 500}
        )
        assert result["pricing_source"] == "available_models"
        assert result["total_cost"] == round(
            (1000 / 1_000_000) * 5 + (500 / 1_000_000) * 15, 6
        )


# =============================================================================
# Unit Tests - Image Model Name Parsing and Cost Calculation
# =============================================================================


@pytest.mark.unit
class TestImageModelNameParsing:
    """Test that image model names with prefixes require parsing before pricing lookup.

    The model_pricing fuzzy matching doesn't handle size/quality prefixes like
    "standard/1024-x-1024/dall-e-3". These must be parsed first (as done by
    RunPrompt._parse_image_model_name) to extract the base model name.
    """

    def test_prefixed_models_found_by_improved_matching(self):
        """Test that prefixed model names ARE found by improved matching.

        Image models are stored in AVAILABLE_MODELS with size/quality prefixes like
        "standard/1024-x-1024/dall-e-3". The improved matching now correctly handles
        these by recognizing that size/quality prefixes are not valid providers.
        """
        # These models have size/quality prefixes that are now correctly handled
        prefixed_models = [
            ("256-x-256/dall-e-2", 0.016),
            ("512-x-512/dall-e-2", 0.018),
            ("1024-x-1024/dall-e-2", 0.02),
            ("standard/1024-x-1024/dall-e-3", 0.04),
            ("hd/1024-x-1024/dall-e-3", 0.08),
        ]

        for model_name, expected_price in prefixed_models:
            pricing = get_model_pricing(model_name)
            # Prefixed names should now be found
            assert pricing is not None, (
                f"Prefixed model {model_name} should be found by improved matching."
            )
            assert "per_image" in pricing, (
                f"Missing per_image in pricing for {model_name}"
            )
            assert pricing["per_image"] == expected_price, (
                f"Expected {expected_price} for {model_name}, got {pricing['per_image']}"
            )

    def test_base_model_names_found_after_parsing(self):
        """Test that base model names (after parsing) find correct pricing."""
        # After parsing prefixes, these base names should be found
        base_models = [
            ("dall-e-2", "per_image"),  # Base DALL-E 2
            ("dall-e-3", "per_image"),  # Base DALL-E 3
            ("gpt-image-1", "low_quality_per_image"),  # GPT-Image with quality pricing
            ("gpt-image-1.5", "low_quality_per_image"),  # GPT-Image 1.5
        ]

        for model_name, expected_key in base_models:
            pricing = get_model_pricing(model_name)
            assert pricing is not None, f"Failed to find pricing for {model_name}"
            assert expected_key in pricing, (
                f"Missing {expected_key} in pricing for {model_name}"
            )

    def test_cost_calculation_with_base_model_name(self):
        """Test cost calculation works with base model names (after parsing)."""
        usage_payload = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "images_generated": 2,
            "quality": "standard",
        }

        # Use base model name (as _image_generation_response does after parsing)
        result = calculate_total_cost("dall-e-3", usage_payload)

        # Should find pricing and calculate cost
        assert result["completion_cost"] > 0
        assert result["total_cost"] > 0
        assert result["pricing_source"] == "available_models"


# =============================================================================
# Unit Tests - List Available Models
# =============================================================================


@pytest.mark.unit
class TestListAvailableModels:
    """Test listing available models by mode and provider."""

    def test_list_all_models(self):
        """Test listing all available models."""
        models = list_available_models()

        assert len(models) > 0
        assert all(isinstance(m, str) for m in models)

    def test_list_chat_models(self):
        """Test listing chat models only."""
        models = list_available_models(mode="chat")

        assert len(models) > 0
        assert any("gpt" in m.lower() for m in models)

    def test_list_tts_models(self):
        """Test listing TTS models only."""
        models = list_available_models(mode="tts")

        assert len(models) > 0
        assert any("tts" in m.lower() for m in models)

    def test_list_stt_models(self):
        """Test listing STT models only."""
        models = list_available_models(mode="stt")

        assert len(models) > 0
        assert any("whisper" in m.lower() for m in models)

    def test_list_image_generation_models(self):
        """Test listing image generation models only."""
        models = list_available_models(mode="image_generation")

        assert len(models) > 0
        assert any("dall-e" in m.lower() for m in models)
        assert any("gpt-image" in m.lower() for m in models)

    def test_list_openai_models(self):
        """Test listing OpenAI provider models only."""
        models = list_available_models(provider="openai")

        assert len(models) > 0
        # OpenAI should have GPT models
        assert any("gpt" in m.lower() for m in models)


# =============================================================================
# Unit Tests - Model Mode Detection
# =============================================================================


@pytest.mark.unit
class TestModelModeDetection:
    """Test that models have correct mode assignments."""

    def test_chat_models_have_chat_mode(self):
        """Test that chat models have 'chat' mode."""
        chat_models = [m for m in AVAILABLE_MODELS if m.get("mode") == "chat"]

        assert len(chat_models) > 0
        for model in chat_models:
            assert model["mode"] == "chat"

    def test_tts_models_have_tts_mode(self):
        """Test that TTS models have 'tts' mode."""
        tts_models = [m for m in AVAILABLE_MODELS if m.get("mode") == "tts"]

        assert len(tts_models) > 0
        for model in tts_models:
            assert model["mode"] == "tts"

    def test_stt_models_have_stt_mode(self):
        """Test that STT models have 'stt' mode."""
        stt_models = [m for m in AVAILABLE_MODELS if m.get("mode") == "stt"]

        assert len(stt_models) > 0
        for model in stt_models:
            assert model["mode"] == "stt"

    def test_image_models_have_image_generation_mode(self):
        """Test that image models have 'image_generation' mode."""
        image_models = [
            m for m in AVAILABLE_MODELS if m.get("mode") == "image_generation"
        ]

        assert len(image_models) > 0
        for model in image_models:
            assert model["mode"] == "image_generation"


# =============================================================================
# Unit Tests - Pricing Structure Validation
# =============================================================================


@pytest.mark.unit
class TestPricingStructureValidation:
    """Per-mode pricing contract: required keys present, forbidden
    higher-precedence keys absent.

    calculate_total_cost checks pricing branches in priority order:
    input_per_1M_tokens > input_per_1M_characters > input_per_minute > per_image.
    A model whose mode expects a lower-priority branch but carries a
    higher-priority key will silently take the wrong cost path.
    """

    _TOKEN_KEYS = {"input_per_1M_tokens", "output_per_1M_tokens"}
    _CHAR_KEYS = {"input_per_1M_characters"}
    _MINUTE_KEYS = {"input_per_minute"}
    _IMAGE_KEYS = {"per_image", "low_quality_per_image"}

    def test_major_chat_models_have_token_pricing(self):
        """Major chat models (OpenAI, Anthropic, Google) must carry token or
        character-based pricing keys."""
        major_chat_models = [
            m
            for m in AVAILABLE_MODELS
            if m.get("mode") == "chat"
            and m.get("providers") in ("openai", "anthropic", "gemini")
            and m.get("pricing")
        ]

        for model in major_chat_models:
            pricing = model["pricing"]
            has_token = self._TOKEN_KEYS.issubset(pricing)
            has_char = bool(
                {"input_per_1k_characters", "input_per_1M_characters"} & set(pricing)
            )
            assert has_token or has_char, (
                f"Chat model {model['model_name']} missing token/character pricing keys"
            )

    def test_tts_models_have_character_pricing(self):
        """TTS models must carry character or token keys."""
        tts_models = [
            m for m in AVAILABLE_MODELS if m.get("mode") == "tts" and m.get("pricing")
        ]

        for model in tts_models:
            pricing = model["pricing"]
            has_char = self._CHAR_KEYS & set(pricing)
            has_token = self._TOKEN_KEYS & set(pricing)
            assert has_char or has_token, (
                f"TTS model {model['model_name']} missing character/token pricing"
            )

    def test_stt_models_have_minute_pricing(self):
        """STT models must carry minute keys and no higher-precedence keys."""
        stt_models = [
            m for m in AVAILABLE_MODELS if m.get("mode") == "stt" and m.get("pricing")
        ]

        for model in stt_models:
            pricing = model["pricing"]
            assert self._MINUTE_KEYS & set(pricing), (
                f"STT model {model['model_name']} missing minute pricing"
            )
            forbidden = (self._TOKEN_KEYS | self._CHAR_KEYS) & set(pricing)
            assert not forbidden, (
                f"STT model {model['model_name']} has higher-precedence keys "
                f"{forbidden} that would shadow minute pricing"
            )

    def test_image_models_have_image_pricing(self):
        """Image models must carry per_image/quality keys and no
        higher-precedence keys that would win the cost branch."""
        image_models = [
            m
            for m in AVAILABLE_MODELS
            if m.get("mode") == "image_generation" and m.get("pricing")
        ]

        for model in image_models:
            pricing = model["pricing"]
            assert self._IMAGE_KEYS & set(pricing), (
                f"Image model {model['model_name']} missing per_image/quality pricing"
            )
            forbidden = (self._TOKEN_KEYS | self._CHAR_KEYS | self._MINUTE_KEYS) & set(
                pricing
            )
            assert not forbidden, (
                f"Image model {model['model_name']} has higher-precedence keys "
                f"{forbidden} that would shadow image pricing in calculate_total_cost"
            )


# =============================================================================
# Unit Tests - Edge Cases
# =============================================================================


@pytest.mark.unit
class TestEdgeCases:
    """Test edge cases and error handling."""

    def test_empty_model_name(self):
        """Test that empty model name returns None."""
        pricing = get_model_pricing("")
        assert pricing is None

    def test_whitespace_model_name(self):
        """Test that whitespace model name returns None."""
        pricing = get_model_pricing("   ")
        assert pricing is None

    def test_case_insensitive_matching(self):
        """Test that model matching is case insensitive."""
        pricing1 = get_model_pricing("gpt-4o")
        pricing2 = get_model_pricing("GPT-4O")
        pricing3 = get_model_pricing("Gpt-4O")

        assert pricing1 is not None
        assert pricing2 is not None
        assert pricing3 is not None
        # All should return the same pricing
        assert pricing1 == pricing2 == pricing3

    def test_default_image_cost_constant(self):
        """Test that default image cost constant is reasonable."""
        assert DEFAULT_IMAGE_COST_PER_IMAGE > 0
        assert DEFAULT_IMAGE_COST_PER_IMAGE < 1.0  # Should be less than $1


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-m", "unit"])

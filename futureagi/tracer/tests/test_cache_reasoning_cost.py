"""Cache-read, cache-write and reasoning token pricing (fleet task #5321).

Pure unit tests: no database. Custom pricing is either disabled
(organization_id=None) or the custom-model lookup is patched.
"""

import json
import math
from collections import ChainMap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.utils import otel as otel_module
from tracer.utils.otel import (
    SpanAttributes,
    _catalog_detail_rates,
    _catalog_tier_rates,
    _detail_usage_counts,
    _normalize_detail_buckets,
    calculate_cost,
)

PARITY_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fi-collector/pkg/pricing/testdata/cache_reasoning_parity.json"
)
COLLECTOR_CATALOG = (
    Path(__file__).resolve().parents[3] / "fi-collector/pkg/pricing/model_prices.json"
)

# The catalog rates these tests price with, copied from the collector's
# embedded model_prices.json. litellm's own map changes between releases and,
# without LITELLM_LOCAL_MODEL_COST_MAP, is fetched remotely at import, so the
# tests must not depend on it.
PINNED_CATALOG = {
    "claude-3-5-sonnet-20241022": {
        "litellm_provider": "anthropic",
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_read_input_token_cost": 3e-07,
        "cache_creation_input_token_cost": 3.75e-06,
    },
    "gpt-4o": {
        "litellm_provider": "openai",
        "input_cost_per_token": 2.5e-06,
        "output_cost_per_token": 1e-05,
        "cache_read_input_token_cost": 1.25e-06,
    },
    "o3-mini": {
        "litellm_provider": "openai",
        "input_cost_per_token": 1.1e-06,
        "output_cost_per_token": 4.4e-06,
        "cache_read_input_token_cost": 5.5e-07,
    },
    "gemini-2.5-pro": {
        "litellm_provider": "vertex_ai-language-models",
        "input_cost_per_token": 1.25e-06,
        "input_cost_per_token_above_200k_tokens": 2.5e-06,
        "output_cost_per_token": 1e-05,
        "output_cost_per_token_above_200k_tokens": 1.5e-05,
        "cache_read_input_token_cost": 1.25e-07,
        "cache_read_input_token_cost_above_200k_tokens": 2.5e-07,
        "cache_creation_input_token_cost_above_200k_tokens": 2.5e-07,
    },
}


@pytest.fixture(autouse=True)
def _pinned_catalog(monkeypatch):
    monkeypatch.setattr(
        otel_module, "model_cost", ChainMap(PINNED_CATALOG, otel_module.model_cost)
    )


QUALIFIED = {"fi.normalization.profile": "test-profile"}

GPT4O_WORKED = 86 * 2.5e-6 + 17817 * 1.25e-6 + 188 * 1e-5


def _close(a, b):
    return math.isclose(a, b, rel_tol=1e-12, abs_tol=0.0)


def _openai_worked_attrs(**extra):
    attrs = {
        "gen_ai.provider.name": "openai",
        "gen_ai.request.model": "gpt-4o",
        "gen_ai.usage.input_tokens": 17903,
        "gen_ai.usage.cache_read_tokens": 17817,
        "gen_ai.usage.output_tokens": 188,
    }
    attrs.update(extra)
    return attrs


# --- constants ---------------------------------------------------------------


def test_reasoning_cost_constant():
    assert SpanAttributes.COST_REASONING == "gen_ai.cost.reasoning"
    assert SpanAttributes.COST_CACHE_READ == "gen_ai.cost.cache_read"
    assert SpanAttributes.COST_CACHE_WRITE == "gen_ai.cost.cache_write"


# --- detail counts -------------------------------------------------------------


def test_detail_counts_first_present_alias_wins():
    attrs = {
        "gen_ai.usage.cache_read.input_tokens": 7,
        "llm.token_count.prompt_details.cache_read": 9,
        "gen_ai.usage.cache_creation_input_tokens": 5,
        "llm.token_count.completion_details.reasoning": 3,
    }
    assert _detail_usage_counts(attrs) == (7, 5, 3)


def test_detail_counts_skip_non_numeric_and_clamp_negative():
    attrs = {
        "gen_ai.usage.cache_read_tokens": "not-a-number",
        "gen_ai.usage.cache_read.input_tokens": "12",
        "gen_ai.usage.cache_write_tokens": -4,
        "gen_ai.usage.output_tokens.reasoning": float("nan"),
        "gen_ai.usage.reasoning.output_tokens": 6.0,
    }
    assert _detail_usage_counts(attrs) == (12, 0, 6)


def test_detail_counts_absent_are_zero():
    assert _detail_usage_counts({}) == (0, 0, 0)


# --- normalization -------------------------------------------------------------


def test_normalize_openai_inclusive():
    buckets = _normalize_detail_buckets(
        {"gen_ai.provider.name": "openai"}, 17903, 188, 17817, 0, 0
    )
    assert buckets == {
        "input": 86,
        "cache_read": 17817,
        "cache_write": 0,
        "output": 188,
        "reasoning": 0,
    }


def test_normalize_openai_reasoning_inclusive():
    buckets = _normalize_detail_buckets(
        {"gen_ai.system": "openai"}, 1000, 500, 0, 0, 300
    )
    assert buckets["input"] == 1000
    assert buckets["output"] == 200
    assert buckets["reasoning"] == 300


def test_normalize_anthropic_exclusive_case_insensitive():
    buckets = _normalize_detail_buckets(
        {"llm.provider": "Anthropic"}, 100, 50, 1000, 200, 0
    )
    assert buckets == {
        "input": 100,
        "cache_read": 1000,
        "cache_write": 200,
        "output": 50,
        "reasoning": 0,
    }


def test_normalize_cache_larger_than_prompt_is_exclusive():
    buckets = _normalize_detail_buckets({}, 10, 5, 30, 0, 0)
    assert buckets["input"] == 10


@pytest.mark.parametrize(
    "provider",
    ["gemini", "google", "vertex_ai", "gcp.gemini", "gcp.vertex_ai", "GCP.Gen_AI"],
)
def test_normalize_gemini_output_exclusive(provider):
    buckets = _normalize_detail_buckets(
        {"gen_ai.provider.name": provider}, 100, 50, 0, 0, 20
    )
    assert buckets["output"] == 50
    assert buckets["reasoning"] == 20


def test_normalize_reasoning_larger_than_completion_is_exclusive():
    buckets = _normalize_detail_buckets({"llm.vendor": "openai"}, 0, 10, 0, 0, 40)
    assert buckets["output"] == 10


def test_provider_check_looks_past_first_alias():
    # Go ProviderIs inspects every provider alias, not only the first one.
    attrs = {"gen_ai.provider.name": "aws.bedrock", "gen_ai.system": "anthropic"}
    assert _normalize_detail_buckets(attrs, 100, 0, 1000, 0, 0)["input"] == 100


# --- rates ---------------------------------------------------------------------


def test_rate_fallback_to_input_and_output():
    entry = {"input_cost_per_token": 2e-6, "output_cost_per_token": 8e-6}
    rates = _catalog_detail_rates(entry, 1000)
    assert rates == {
        "input": 2e-6,
        "cache_read": 2e-6,
        "cache_write": 2e-6,
        "output": 8e-6,
        "reasoning": 8e-6,
    }


def test_rate_zero_values_fall_back():
    entry = {
        "input_cost_per_token": 2e-6,
        "output_cost_per_token": 8e-6,
        "cache_read_input_token_cost": 0,
        "cache_creation_input_token_cost": 0.0,
        "output_cost_per_reasoning_token": 0,
    }
    rates = _catalog_detail_rates(entry, 1000)
    assert rates["cache_read"] == 2e-6
    assert rates["cache_write"] == 2e-6
    assert rates["reasoning"] == 8e-6


def test_rate_explicit_detail_rates():
    entry = {
        "input_cost_per_token": 2e-6,
        "output_cost_per_token": 8e-6,
        "cache_read_input_token_cost": 5e-7,
        "cache_creation_input_token_cost": 2.5e-6,
        "output_cost_per_reasoning_token": 1e-5,
    }
    rates = _catalog_detail_rates(entry, 1000)
    assert rates["cache_read"] == 5e-7
    assert rates["cache_write"] == 2.5e-6
    assert rates["reasoning"] == 1e-5


def test_rate_200k_cache_tier_is_strict():
    entry = {
        "input_cost_per_token": 1e-6,
        "output_cost_per_token": 4e-6,
        "input_cost_per_token_above_200k_tokens": 2e-6,
        "output_cost_per_token_above_200k_tokens": 6e-6,
        "cache_read_input_token_cost": 1e-7,
        "cache_read_input_token_cost_above_200k_tokens": 2e-7,
        "cache_creation_input_token_cost": 1.5e-6,
        "cache_creation_input_token_cost_above_200k_tokens": 3e-6,
    }
    at = _catalog_detail_rates(entry, 200_000)
    assert (at["input"], at["output"], at["cache_read"], at["cache_write"]) == (
        1e-6,
        4e-6,
        1e-7,
        1.5e-6,
    )
    above = _catalog_detail_rates(entry, 200_001)
    assert (
        above["input"],
        above["output"],
        above["cache_read"],
        above["cache_write"],
    ) == (2e-6, 6e-6, 2e-7, 3e-6)


def test_tier_loop_keeps_lower_rate_when_tier_is_zero():
    entry = {
        "input_cost_per_token": 1e-6,
        "output_cost_per_token": 4e-6,
        "input_cost_per_token_above_128k_tokens": 2e-6,
        "output_cost_per_token_above_128k_tokens": 0,
        "input_cost_per_token_above_200k_tokens": 0,
        "output_cost_per_token_above_200k_tokens": 5e-6,
    }
    assert _catalog_tier_rates(entry, 128_000) == (1e-6, 4e-6)
    assert _catalog_tier_rates(entry, 150_000) == (2e-6, 4e-6)
    assert _catalog_tier_rates(entry, 300_000) == (2e-6, 5e-6)


# --- calculate_cost ------------------------------------------------------------


def test_worked_openai_case_qualified():
    attrs = _openai_worked_attrs(**QUALIFIED)
    cost = calculate_cost(attrs, 17903, 188, "gpt-4o", None)
    assert _close(cost, GPT4O_WORKED)
    assert _close(cost, 0.02436625)
    assert attrs["fi.cost.kind"] == "estimated"
    assert _close(attrs[SpanAttributes.COST_CACHE_READ], 17817 * 1.25e-6)
    assert SpanAttributes.COST_CACHE_WRITE not in attrs
    assert SpanAttributes.COST_REASONING not in attrs
    for key in ("gen_ai.cost.input", "gen_ai.cost.output", "gen_ai.cost.total"):
        assert key not in attrs


def test_legacy_unqualified_span_is_also_priced_in_detail():
    attrs = _openai_worked_attrs()
    cost = calculate_cost(attrs, 17903, 188, "gpt-4o", None)
    assert _close(cost, GPT4O_WORKED)
    assert "fi.cost.kind" not in attrs
    assert _close(attrs[SpanAttributes.COST_CACHE_READ], 17817 * 1.25e-6)


def test_anthropic_exclusive_case():
    attrs = {
        "gen_ai.provider.name": "anthropic",
        "gen_ai.usage.cache_read_tokens": 1000,
        "gen_ai.usage.cache_creation_input_tokens": 200,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 100, 50, "claude-3-5-sonnet-20241022", None)
    expected = (((100 * 3e-6 + 1000 * 3e-7) + 200 * 3.75e-6) + 50 * 1.5e-5) + 0 * 1.5e-5
    assert _close(cost, expected)
    assert attrs["fi.cost.kind"] == "estimated"
    assert _close(attrs[SpanAttributes.COST_CACHE_READ], 1000 * 3e-7)
    assert _close(attrs[SpanAttributes.COST_CACHE_WRITE], 200 * 3.75e-6)
    assert SpanAttributes.COST_REASONING not in attrs


def test_openai_reasoning_case_writes_reasoning_cost():
    attrs = {
        "gen_ai.provider.name": "openai",
        "gen_ai.usage.reasoning_tokens": 300,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 1000, 500, "o3-mini", None)
    assert _close(cost, 1000 * 1.1e-6 + 200 * 4.4e-6 + 300 * 4.4e-6)
    assert _close(attrs[SpanAttributes.COST_REASONING], 300 * 4.4e-6)
    assert SpanAttributes.COST_CACHE_READ not in attrs


@pytest.mark.parametrize("reported", [0, 0.0, "0", 0.5])
def test_reported_usd_still_wins(reported):
    attrs = _openai_worked_attrs(**QUALIFIED, **{"gen_ai.cost.total": reported})
    cost = calculate_cost(attrs, 17903, 188, "gpt-4o", None)
    assert cost == float(reported)
    assert attrs["fi.cost.kind"] == "provider_reported"
    assert SpanAttributes.COST_CACHE_READ not in attrs


def test_non_additive_is_still_zero():
    attrs = _openai_worked_attrs(**QUALIFIED, **{"fi.usage.contribution": "none"})
    assert calculate_cost(attrs, 17903, 188, "gpt-4o", None) == 0
    assert attrs["fi.cost.kind"] == "unknown"
    assert SpanAttributes.COST_CACHE_READ not in attrs


def test_unpriceable_model_stays_unknown():
    attrs = {"gen_ai.usage.cache_read_tokens": 40, **QUALIFIED}
    assert calculate_cost(attrs, 100, 20, "synthetic-model", None) == 0
    assert attrs["fi.cost.kind"] == "unknown"
    assert SpanAttributes.COST_CACHE_READ not in attrs


def test_empty_model_is_not_priced():
    attrs = {"gen_ai.usage.cache_read_tokens": 40, **QUALIFIED}
    assert calculate_cost(attrs, 100, 20, "", None) == 0
    assert attrs["fi.cost.kind"] == "unknown"


def test_no_detail_counts_keeps_two_count_path():
    attrs = {"gen_ai.usage.cache_read_tokens": 0, **QUALIFIED}
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=0.25
    ) as price:
        assert calculate_cost(attrs, 100, 20, "gpt-4o", None) == 0.25
    price.assert_called_once()
    assert attrs["fi.cost.kind"] == "estimated"
    assert SpanAttributes.COST_CACHE_READ not in attrs


def test_numeric_string_detail_counts():
    attrs = _openai_worked_attrs(**QUALIFIED)
    attrs["gen_ai.usage.cache_read_tokens"] = "17817"
    cost = calculate_cost(attrs, "17903", "188", "gpt-4o", None)
    assert _close(cost, GPT4O_WORKED)


def test_provider_prefixed_catalog_key():
    attrs = _openai_worked_attrs(**QUALIFIED)
    cost = calculate_cost(attrs, 17903, 188, "openai/gpt-4o", None)
    assert _close(cost, GPT4O_WORKED)


def test_exact_custom_rule_wins_with_two_count_math_on_totals():
    custom = SimpleNamespace(input_token_cost=1.0, output_token_cost=2.0)
    attrs = _openai_worked_attrs(**QUALIFIED)
    with patch(
        "tracer.utils.otel._select_custom_pricing_model", return_value=custom
    ) as select:
        cost = calculate_cost(attrs, 17903, 188, "gpt-4o", "org-1")
    select.assert_called_once_with("org-1", "gpt-4o", include_patterns=False)
    # promptTotal = 86 + 17817 = 17903, completionTotal = 188.
    assert cost == 17903 * (1.0 / 1_000_000) + 188 * (2.0 / 1_000_000)
    assert attrs["fi.cost.kind"] == "estimated"
    assert SpanAttributes.COST_CACHE_READ not in attrs


def test_custom_pattern_only_when_catalog_misses():
    custom = SimpleNamespace(input_token_cost=1.0, output_token_cost=1.0)
    attrs = {"gen_ai.usage.cache_read_tokens": 40, **QUALIFIED}
    with patch(
        "tracer.utils.otel._select_custom_pricing_model", return_value=custom
    ) as select:
        cost = calculate_cost(attrs, 100, 20, "synthetic-model", "org-1")
    select.assert_called_once_with("org-1", "synthetic-model", include_patterns=True)
    assert cost == 100 * (1.0 / 1_000_000) + 20 * (1.0 / 1_000_000)


def test_catalog_used_when_no_custom_rule():
    attrs = _openai_worked_attrs(**QUALIFIED)
    with patch("tracer.utils.otel._select_custom_pricing_model", return_value=None):
        cost = calculate_cost(attrs, 17903, 188, "gpt-4o", "org-1")
    assert _close(cost, GPT4O_WORKED)


# --- Go == Django parity fixture -------------------------------------------------


def _parity_cases():
    if not PARITY_FIXTURE.exists():
        return []
    return json.loads(PARITY_FIXTURE.read_text())


def test_parity_fixture_contains_required_cases():
    if not PARITY_FIXTURE.exists():
        pytest.skip(f"parity fixture absent: {PARITY_FIXTURE}")
    cases = _parity_cases()
    keys = {(c["model"], c["provider"]) for c in cases}
    assert ("gpt-4o", "openai") in keys
    assert ("claude-3-5-sonnet-20241022", "anthropic") in keys
    assert ("o3-mini", "openai") in keys


@pytest.mark.parametrize("case", _parity_cases(), ids=lambda c: c["name"])
def test_parity_fixture_case(case):
    if not PARITY_FIXTURE.exists():
        pytest.skip(f"parity fixture absent: {PARITY_FIXTURE}")
    attrs = {"gen_ai.provider.name": case["provider"], **QUALIFIED}
    if case["cache_read"]:
        attrs[case.get("cache_read_key", "gen_ai.usage.cache_read_tokens")] = case[
            "cache_read"
        ]
    if case["cache_write"]:
        attrs[case.get("cache_write_key", "gen_ai.usage.cache_write_tokens")] = case[
            "cache_write"
        ]
    if case["reasoning"]:
        attrs[case.get("reasoning_key", "gen_ai.usage.output_tokens.reasoning")] = case[
            "reasoning"
        ]

    cost = calculate_cost(
        attrs, case["prompt_tokens"], case["completion_tokens"], case["model"], None
    )
    assert math.isclose(cost, case["expected_cost"], rel_tol=1e-12)
    assert attrs["fi.cost.kind"] == "estimated"

    expected = case["expected_buckets"]
    for bucket, key in (
        ("cache_read", SpanAttributes.COST_CACHE_READ),
        ("cache_write", SpanAttributes.COST_CACHE_WRITE),
        ("reasoning", SpanAttributes.COST_REASONING),
    ):
        if case[bucket] > 0:
            assert math.isclose(attrs[key], expected[bucket], rel_tol=1e-12), bucket
        else:
            assert key not in attrs

    families = tuple(
        otel_module._key_family(case.get(f"{bucket}_key", default))
        for bucket, default in (
            ("cache_read", "gen_ai.usage.cache_read_tokens"),
            ("cache_write", "gen_ai.usage.cache_write_tokens"),
            ("reasoning", "gen_ai.usage.output_tokens.reasoning"),
        )
    )
    buckets = _normalize_detail_buckets(
        attrs,
        case["prompt_tokens"],
        case["completion_tokens"],
        case["cache_read"],
        case["cache_write"],
        case["reasoning"],
        model=case["model"],
        families=families,
    )
    rates = _catalog_detail_rates(
        otel_module.model_cost[case["model"]],
        buckets["input"] + buckets["cache_read"] + buckets["cache_write"],
    )
    for bucket in ("input", "cache_read", "cache_write", "output", "reasoning"):
        assert math.isclose(
            buckets[bucket] * rates[bucket],
            expected[bucket],
            rel_tol=1e-12,
            abs_tol=0.0,
        ) or (expected[bucket] == 0 and buckets[bucket] * rates[bucket] == 0), bucket


# --- collector parity edge cases ---------------------------------------------


def test_negative_prompt_or_completion_counts_are_zero_like_the_collector():
    attrs = {
        "gen_ai.provider.name": "openai",
        "gen_ai.usage.cache_read_tokens": 10,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, -100, 5, "gpt-4o", None)
    assert _close(cost, 10 * 1.25e-6 + 5 * 1e-5)
    attrs = {
        "gen_ai.provider.name": "openai",
        "gen_ai.usage.reasoning_tokens": 10,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 5, -100, "gpt-4o", None)
    assert cost >= 0
    assert _close(cost, 5 * 2.5e-6 + 10 * 1e-5)


def test_huge_float_detail_count_is_capped_at_2_pow_53_like_the_collector():
    assert _detail_usage_counts({"gen_ai.usage.cache_read_tokens": 1e300}) == (
        2**53,
        0,
        0,
    )


# --- pinned catalog --------------------------------------------------------------


def test_pinned_catalog_matches_the_collector_catalog():
    if not COLLECTOR_CATALOG.exists():
        pytest.skip(f"collector catalog absent: {COLLECTOR_CATALOG}")
    catalog = json.loads(COLLECTOR_CATALOG.read_text())
    for model, rates in PINNED_CATALOG.items():
        for key, value in rates.items():
            assert catalog[model][key] == value, (model, key)


# --- which counts include the cache and reasoning tokens ---------------------------


CLAUDE = "claude-3-5-sonnet-20241022"


def test_bedrock_claude_prompt_excludes_cache():
    attrs = {
        "gen_ai.system": "aws.bedrock",
        "gen_ai.usage.cache_read_input_tokens": 300,
        "gen_ai.usage.cache_creation_input_tokens": 400,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 1500, 80, CLAUDE, None)
    expected = 1500 * 3e-6 + 300 * 3e-7 + 400 * 3.75e-6 + 80 * 1.5e-5
    assert _close(cost, expected)
    assert _close(cost, 0.00729)


@pytest.mark.parametrize(
    "attrs, model, counts, expected",
    [
        (
            {"gen_ai.provider.name": "gcp.vertex_ai"},
            "claude-3-5-sonnet-v2@20241022",
            (2000, 100, 500, 0, 0),
            (2000, 500, 0, 100, 0),
        ),
        (
            {"llm.provider": "vertex_ai"},
            "anthropic.claude-3-haiku",
            (2000, 100, 0, 500, 0),
            (2000, 0, 500, 100, 0),
        ),
        (
            {"gen_ai.provider.name": "gcp.vertex_ai"},
            "claude-3-7-sonnet@20250219",
            (100, 500, 0, 0, 200),
            (100, 0, 0, 300, 200),
        ),
        (
            {"gen_ai.provider.name": "gcp.vertex_ai"},
            "gemini-2.5-pro",
            (2000, 100, 500, 0, 0),
            (1500, 500, 0, 100, 0),
        ),
        (
            {"llm.provider": "bedrock"},
            "us.anthropic.claude-3-5-sonnet-20241022-v2:0",
            (1500, 80, 300, 0, 0),
            (1500, 300, 0, 80, 0),
        ),
        (
            {"gen_ai.system": "aws.bedrock"},
            "amazon.nova-pro-v1:0",
            (1500, 80, 300, 0, 0),
            (1200, 300, 0, 80, 0),
        ),
    ],
    ids=[
        "vertex-claude-cache",
        "vertex-anthropic-dot-model",
        "vertex-claude-thinking-included",
        "vertex-gemini-cache-included",
        "bedrock-alias-claude",
        "bedrock-non-claude",
    ],
)
def test_prompt_split_by_provider_and_model(attrs, model, counts, expected):
    buckets = _normalize_detail_buckets(attrs, *counts, model=model)
    assert (
        buckets["input"],
        buckets["cache_read"],
        buckets["cache_write"],
        buckets["output"],
        buckets["reasoning"],
    ) == expected


def test_standard_cache_read_name_is_part_of_the_prompt_for_anthropic():
    attrs = {
        "gen_ai.provider.name": "anthropic",
        "gen_ai.usage.cache_read.input_tokens": 9000,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 10000, 100, CLAUDE, None)
    assert _close(cost, 1000 * 3e-6 + 9000 * 3e-7 + 100 * 1.5e-5)


def test_standard_cache_creation_name_is_part_of_the_prompt_for_anthropic():
    attrs = {
        "gen_ai.provider.name": "anthropic",
        "gen_ai.usage.cache_creation.input_tokens": 400,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 1000, 100, CLAUDE, None)
    assert _close(cost, 600 * 3e-6 + 400 * 3.75e-6 + 100 * 1.5e-5)


def test_standard_reasoning_name_is_part_of_the_completion_for_gemini():
    attrs = {
        "gen_ai.provider.name": "gcp.gemini",
        "gen_ai.usage.reasoning.output_tokens": 2000,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 1000, 3000, "gemini-2.5-pro", None)
    assert _close(cost, 1000 * 1.25e-6 + 1000 * 1e-5 + 2000 * 1e-5)


def test_openinference_details_are_part_of_the_counts():
    attrs = {
        "llm.provider": "anthropic",
        "llm.token_count.prompt_details.cache_read": 300,
        "llm.token_count.prompt_details.cache_write": 200,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 1000, 50, CLAUDE, None)
    assert _close(cost, 500 * 3e-6 + 300 * 3e-7 + 200 * 3.75e-6 + 50 * 1.5e-5)

    attrs = {
        "llm.provider": "google",
        "llm.token_count.completion_details.reasoning": 200,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 100, 300, "gemini-2.5-pro", None)
    assert _close(cost, 100 * 1.25e-6 + 100 * 1e-5 + 200 * 1e-5)


def test_mixed_families_only_native_count_follows_the_provider():
    attrs = {
        "gen_ai.provider.name": "anthropic",
        "gen_ai.usage.cache_read.input_tokens": 300,
        "gen_ai.usage.cache_creation_input_tokens": 200,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 1000, 50, CLAUDE, None)
    assert _close(cost, 700 * 3e-6 + 300 * 3e-7 + 200 * 3.75e-6 + 50 * 1.5e-5)


def test_detail_count_reports_the_matched_family():
    from tracer.utils.otel import _CACHE_READ_TOKEN_KEYS, _detail_count

    assert _detail_count(
        {"gen_ai.usage.cache_read.input_tokens": 7}, _CACHE_READ_TOKEN_KEYS
    ) == (7, "standard")
    assert _detail_count(
        {"llm.token_count.prompt_details.cache_read": 7}, _CACHE_READ_TOKEN_KEYS
    ) == (7, "openinference")
    assert _detail_count(
        {"gen_ai.usage.cache_read_input_tokens": 7}, _CACHE_READ_TOKEN_KEYS
    ) == (7, "native")
    assert _detail_count({}, _CACHE_READ_TOKEN_KEYS) == (0, None)


# --- caller-supplied bucket costs, count clamp ------------------------------------


def test_caller_bucket_costs_are_not_overwritten():
    attrs = {
        "gen_ai.provider.name": "openai",
        "gen_ai.usage.cache_read_tokens": 400,
        "gen_ai.usage.cache_write_tokens": 100,
        "gen_ai.usage.reasoning_tokens": 300,
        SpanAttributes.COST_CACHE_READ: 0.125,
        SpanAttributes.COST_CACHE_WRITE: "0.5",
        **QUALIFIED,
    }
    calculate_cost(attrs, 1000, 500, "o3-mini", None)
    assert attrs[SpanAttributes.COST_CACHE_READ] == 0.125
    assert attrs[SpanAttributes.COST_CACHE_WRITE] == "0.5"
    assert _close(attrs[SpanAttributes.COST_REASONING], 300 * 4.4e-6)


def test_out_of_range_int_detail_count_is_skipped_like_the_collector():
    # adapter.Split keeps only ints within +-2**53 in the number map, so
    # detailCount moves on to the next alias.
    for huge in (2**60, -(2**60), 10**400):
        assert _detail_usage_counts(
            {
                "gen_ai.usage.cache_read_tokens": huge,
                "gen_ai.usage.cache_read.input_tokens": 5,
            }
        ) == (5, 0, 0)
    attrs = {
        "gen_ai.provider.name": "openai",
        "gen_ai.usage.cache_read_tokens": 2**60,
        "gen_ai.usage.cache_read.input_tokens": 5,
        **QUALIFIED,
    }
    cost = calculate_cost(attrs, 1000, 100, "gpt-4o", None)
    assert _close(cost, 995 * 2.5e-6 + 5 * 1.25e-6 + 100 * 1e-5)

import math
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.normalization import normalize_attributes
from tracer.utils.otel import (
    _convert_single_span,
    calculate_cost,
    calculate_cost_with_availability,
)


@pytest.mark.parametrize(
    "key",
    [
        "gen_ai.usage.cache_read_tokens",
        "gen_ai.usage.cache_write_tokens",
        "gen_ai.usage.cache_read.input_tokens",
        "gen_ai.usage.cache_write.input_tokens",
        "gen_ai.usage.output_tokens.reasoning",
        "gen_ai.usage.reasoning.output_tokens",
    ],
)
def test_qualified_detailed_usage_on_unpriceable_model_is_unknown(key):
    attrs = normalize_attributes(
        {key: 40}, {"name": "github.copilot", "version": "1.0.98"}
    )
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=0.5
    ) as price:
        assert calculate_cost(attrs, 100, 20, "synthetic-model") == 0
        assert attrs["fi.cost.kind"] == "unknown"
        price.assert_not_called()


# P=100, C=20, detail count 40, no provider: OpenAI-style inclusive counts.
# gpt-4o has a cache-read rate (1.25e-6) but no cache-write or reasoning rate,
# so those buckets fall back to the input (2.5e-6) / output (1e-5) rate.
_CACHE_READ = ((60 * 2.5e-6 + 40 * 1.25e-6) + 0 * 2.5e-6) + 20 * 1e-5 + 0 * 1e-5
_CACHE_WRITE = ((60 * 2.5e-6 + 0 * 1.25e-6) + 40 * 2.5e-6) + 20 * 1e-5 + 0 * 1e-5
# Reasoning 40 > completion 20, so output stays 20 (already exclusive).
_REASONING = ((100 * 2.5e-6 + 0 * 1.25e-6) + 0 * 2.5e-6) + 20 * 1e-5 + 40 * 1e-5


@pytest.mark.parametrize(
    "key,expected",
    [
        ("gen_ai.usage.cache_read_tokens", _CACHE_READ),
        ("gen_ai.usage.cache_write_tokens", _CACHE_WRITE),
        ("gen_ai.usage.cache_read.input_tokens", _CACHE_READ),
        ("gen_ai.usage.cache_write.input_tokens", _CACHE_WRITE),
        ("gen_ai.usage.output_tokens.reasoning", _REASONING),
        ("gen_ai.usage.reasoning.output_tokens", _REASONING),
    ],
)
def test_qualified_detailed_usage_on_catalog_model_is_estimated(key, expected):
    attrs = normalize_attributes(
        {key: 40}, {"name": "github.copilot", "version": "1.0.98"}
    )
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=0.5
    ) as price:
        cost = calculate_cost(attrs, 100, 20, "gpt-4o")
    assert math.isclose(cost, expected, rel_tol=1e-12)
    assert attrs["fi.cost.kind"] == "estimated"
    price.assert_not_called()


@pytest.mark.parametrize(
    "attrs, expected",
    [
        ({"gen_ai.usage.total_cost": 0.75}, 0.75),
        ({"gen_ai.usage.total_cost": "0.75"}, 0.75),
        ({"gen_ai.usage.total_cost": 0}, 0.0),
        ({"gen_ai.usage.input_cost": 0.25, "gen_ai.usage.output_cost": 0.5}, 0.75),
        ({"gen_ai.usage.total_cost": 1.0, "gen_ai.usage.input_cost": 0.25}, 1.0),
        ({"gen_ai.cost.total": 2.0, "gen_ai.usage.total_cost": 1.0}, 2.0),
        # Precedence goes to a finite, parseable value, not to a present key.
        ({"gen_ai.cost.total": "n/a", "gen_ai.usage.total_cost": 0.7}, 0.7),
        ({"gen_ai.cost.total": "inf", "gen_ai.usage.total_cost": 0.7}, 0.7),
        ({"gen_ai.cost.total": "n/a", "llm.cost.total": 0.25}, 0.25),
        (
            {
                "gen_ai.cost.input": 1e308,
                "gen_ai.cost.output": 1e308,
                "gen_ai.usage.total_cost": 0.7,
            },
            0.7,
        ),
        ({"gen_ai.cost.input": "n/a", "gen_ai.cost.output": 0.02}, 0.02),
        # An explicit numeric zero is still authoritative.
        ({"gen_ai.cost.total": 0, "gen_ai.usage.total_cost": 0.7}, 0.0),
        # Nested attributes are read as the canonical cost keys are.
        ({"gen_ai": {"usage": {"total_cost": 0.75}}}, 0.75),
        ({"gen_ai": {"usage": {"input_cost": 0.25, "output_cost": 0.5}}}, 0.75),
        # An unusable flat value does not hide the same alias's nested amount;
        # a usable flat zero still wins over it.
        (
            {
                "gen_ai.usage.total_cost": "n/a",
                "gen_ai": {"usage": {"total_cost": 0.75}},
            },
            0.75,
        ),
        (
            {"gen_ai.usage.total_cost": 0, "gen_ai": {"usage": {"total_cost": 0.75}}},
            0.0,
        ),
    ],
)
def test_sender_reported_cost_is_kept_not_repriced(attrs, expected):
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=9.0
    ) as price:
        assert calculate_cost(dict(attrs), 100, 20, "synthetic-model") == expected
        price.assert_not_called()


@pytest.mark.parametrize(
    "attrs",
    [
        {"gen_ai.usage.total_cost": "n/a"},
        {"gen_ai.cost.total": "n/a"},
        {"gen_ai.cost.total": "nan"},
        {"gen_ai.cost.input": 1e308, "gen_ai.cost.output": 1e308},
        {"gen_ai.usage.input_cost": 1e308, "gen_ai.usage.output_cost": 1e308},
    ],
)
def test_unusable_cost_falls_back_to_token_pricing(attrs):
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=9.0):
        assert calculate_cost(dict(attrs), 100, 20, "synthetic-model") == 9.0


@pytest.mark.parametrize(
    "key",
    ["gen_ai.usage.total_cost", "gen_ai.usage.input_cost", "gen_ai.usage.output_cost"],
)
@pytest.mark.parametrize("flag", [True, False])
def test_boolean_cost_is_not_a_reported_amount(key, flag):
    # Only a numeric zero suppresses pricing (see the 0 case above).
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=9.0
    ) as price:
        assert calculate_cost({key: flag}, 100, 20, "synthetic-model") == 9.0
        price.assert_called_once()


def test_openllmetry_batch_keeps_sender_reported_cost():
    span = {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024601000000000,
        "attributes": {
            "traceloop.workflow.name": "synthetic",
            "llm.request.type": "chat",
            "gen_ai.request.model": "synthetic-model",
            "gen_ai.usage.input_tokens": 100,
            "gen_ai.usage.output_tokens": 20,
        },
    }
    cases = [
        ({"gen_ai.usage.total_cost": 0.75}, 0.75),
        ({"gen_ai.cost.total": 0, "gen_ai.usage.total_cost": 0.7}, 0.0),
        (
            {
                "gen_ai.cost.input": 0.125,
                "gen_ai.cost.output": 0.25,
                "gen_ai.usage.total_cost": 0.7,
            },
            0.375,
        ),
        ({"gen_ai.usage.total_cost": -1}, 9.0),
        ({"gen_ai.usage.input_cost": -1}, 9.0),
        ({"gen_ai.usage.output_cost": -1}, 9.0),
        ({"gen_ai.usage.total_cost": 0}, 0.0),
        # The sender's components survive the adapter: their sum, not an estimate.
        ({"gen_ai.usage.input_cost": 0.25, "gen_ai.usage.output_cost": 0.5}, 0.75),
    ]
    spans = [
        {**span, "span_id": f"{i:016x}", "attributes": {**span["attributes"], **cost}}
        for i, (cost, _) in enumerate(cases, start=1)
    ]
    normalize_span_attributes(spans)
    project = SimpleNamespace(id="project", trace_type="observe")
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=9.0
    ) as price:
        for item, (_, expected) in zip(spans, cases, strict=True):
            result = _convert_single_span(
                item, {("test", "org", "observe"): project}, {}, "org"
            )
            assert result["observation_span"]["cost"] == expected
        assert price.call_count == 3


def test_openllmetry_batch_keeps_cache_usage_for_pricing():
    """A qualified OpenLLMetry span that reports cached input without a billed
    amount has an unknown price, not an estimate as if all input were uncached."""
    span = {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "project_name": "test",
        "project_type": "observe",
        "scope": {"name": "github.copilot", "version": "1.0.98"},
        "start_time": 1792024600000000000,
        "end_time": 1792024601000000000,
        "attributes": {
            "traceloop.workflow.name": "synthetic",
            "llm.request.type": "chat",
            "gen_ai.request.model": "synthetic-model",
            "gen_ai.usage.input_tokens": 100,
            "gen_ai.usage.output_tokens": 20,
            "gen_ai.usage.cache_read_tokens": 40,
        },
    }
    normalize_span_attributes([span])
    project = SimpleNamespace(id="project", trace_type="observe")
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=9.0
    ) as price:
        result = _convert_single_span(
            span, {("test", "org", "observe"): project}, {}, "org"
        )
    price.assert_not_called()
    row = result["observation_span"]
    assert row["cost"] == 0.0
    assert row["span_attributes"]["fi.cost.kind"] == "unknown"


@pytest.mark.parametrize(
    "attrs, price, expected",
    [
        # A reported charge wins over an incoming unknown label.
        (
            {"gen_ai.usage.total_cost": 0.75, "fi.cost.kind": "unknown"},
            9.0,
            (0.75, True, "provider_reported"),
        ),
        # A token estimate is an estimate, whatever the sender claimed.
        ({"fi.cost.kind": "provider_reported"}, 9.0, (9.0, True, "estimated")),
        # No rate: no price, even under an incoming known-price label.
        ({"fi.cost.kind": "estimated"}, None, (0, False, "unknown")),
        ({"fi.cost.kind": "provider_reported"}, None, (0, False, "unknown")),
    ],
)
def test_qualified_cost_kind_names_the_winning_source(attrs, price, expected):
    attrs = {"fi.normalization.profile": "synthetic", **attrs}
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=price):
        cost, known = calculate_cost_with_availability(
            attrs, 100, 20, "synthetic-model"
        )
    assert (cost, known, attrs["fi.cost.kind"]) == expected


@pytest.mark.parametrize(
    "extra, price, expected",
    [
        (
            {"gen_ai.usage.total_cost": 0.75, "fi.cost.kind": "unknown"},
            9.0,
            (0.75, "provider_reported", 0),
        ),
        ({"fi.cost.kind": "provider_reported"}, 9.0, (9.0, "estimated", 1)),
        # No rate: stored as 0, labelled unknown.
        ({"fi.cost.kind": "estimated"}, None, (0.0, "unknown", 1)),
    ],
)
def test_qualified_conversion_labels_the_winning_source(extra, price, expected):
    """Through the batch converter, the stored amount and its label agree,
    whatever label the span arrived with."""
    span = {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "project_name": "test",
        "project_type": "observe",
        "scope": {"name": "github.copilot", "version": "1.0.98"},
        "start_time": 1792024600000000000,
        "end_time": 1792024601000000000,
        "attributes": {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "synthetic-model",
            "gen_ai.usage.input_tokens": 100,
            "gen_ai.usage.output_tokens": 20,
            **extra,
        },
    }
    project = SimpleNamespace(id="project", trace_type="observe")
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=price
    ) as pricer:
        row = _convert_single_span(
            span, {("test", "org", "observe"): project}, {}, "org"
        )["observation_span"]
    kind = row["span_attributes"]["fi.cost.kind"]
    assert (row["cost"], kind, pricer.call_count) == expected


def test_overflowing_estimate_is_no_price():
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=float("inf")
    ):
        result = calculate_cost_with_availability({}, 100, 20, "synthetic-model")
    assert result == (0, False)

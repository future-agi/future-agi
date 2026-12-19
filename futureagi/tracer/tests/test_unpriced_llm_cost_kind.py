"""An LLM span with token usage and no price is labelled unknown.

Python ingest used to label cost provenance only for spans with a producer
profile, so a plain OTel LLM span for a model with no catalog price stored a
bare 0 that every read path took as known free usage. The collector already
labels these spans; this pins the same rule on the Python converters.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.utils.otel import _convert_single_span, calculate_cost_with_availability


def _llm_span(extra=None, kind="chat"):
    return {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024601000000000,
        "attributes": {
            "gen_ai.operation.name": kind,
            "gen_ai.request.model": "unlisted-model",
            "gen_ai.usage.input_tokens": 100,
            "gen_ai.usage.output_tokens": 21,
            **(extra or {}),
        },
    }


def _convert(span, price=None):
    project = SimpleNamespace(id="project", trace_type="observe")
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=price):
        return _convert_single_span(
            span, {("test", "org", "observe"): project}, {}, "org"
        )["observation_span"]


@pytest.mark.parametrize(
    "extra, expected",
    [
        # An explicit amount is kept and is a price.
        ({"gen_ai.cost.total": 0.037}, (0.037, None)),
        # An explicit zero is known free usage, not a missing price.
        ({"gen_ai.cost.total": 0}, (0.0, None)),
        # No amount and no rate: stored as 0, labelled unknown.
        ({}, (0.0, "unknown")),
    ],
)
def test_unlisted_model_spans_tell_unpriced_from_free(extra, expected):
    row = _convert(_llm_span(extra))
    kind = row["span_attributes"].get("fi.cost.kind")
    assert row["cost"] == pytest.approx(expected[0])
    assert kind == expected[1]
    assert (row["prompt_tokens"], row["completion_tokens"]) == (100, 21)


def test_a_priced_unqualified_llm_span_keeps_no_label():
    row = _convert(_llm_span(), price=0.5)
    assert row["cost"] == pytest.approx(0.5)
    assert "fi.cost.kind" not in row["span_attributes"]


def test_a_non_llm_span_with_tokens_is_not_labelled():
    # An agent or chain span may carry token totals without being a billable
    # request; only LLM spans get the label, as in the collector.
    row = _convert(_llm_span(kind="invoke_agent"))
    assert "fi.cost.kind" not in row["span_attributes"]


@pytest.mark.parametrize(
    "observation_type, prompt, completion, total, kind",
    [
        ("llm", 100, 21, None, "unknown"),
        ("llm", None, None, 121, "unknown"),
        ("llm", 0, 0, 0, None),
        ("chain", 100, 21, 121, None),
        ("", 100, 21, 121, None),
    ],
)
def test_unknown_label_needs_an_llm_span_with_usage(
    observation_type, prompt, completion, total, kind
):
    attrs = {}
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=None):
        result = calculate_cost_with_availability(
            attrs,
            prompt,
            completion,
            "unlisted-model",
            observation_type=observation_type,
            total_tokens=total,
        )
    assert result == (0, False)
    assert attrs.get("fi.cost.kind") == kind


def test_detailed_usage_keeps_the_unqualified_compatibility_path():
    # Cache units on an unqualified span are still priced from the two counts;
    # only a producer profile turns them into an unknown price.
    attrs = {"gen_ai.usage.cache_read_tokens": 40}
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0.5):
        result = calculate_cost_with_availability(
            attrs, 100, 21, "synthetic-model", observation_type="llm"
        )
    assert result == (0.5, True)
    assert "fi.cost.kind" not in attrs

"""Legacy kind aliases must agree with downstream LLM classification."""

import json
import math

import pytest

from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.adapters.otel_genai import OtelGenAIAdapter, _set_tool_io
from tracer.utils.nonfinite_floats import DROPPED_TOKEN_COUNT_KEY
from tracer.utils.otel import NumberFieldError, SpanAttributes


@pytest.mark.parametrize(
    "key",
    ["llm.request.type", "fi.span.kind", "gen_ai.span.kind", "openinference.span.kind"],
)
@pytest.mark.parametrize(
    "kind",
    [
        "chat",
        "llm",
        "LLM",
        " Llm ",
        "generate_content",
        "text_completion",
        "completion",
    ],
)
def test_kind_aliases_preserve_indexed_content_and_legacy_fields(key, kind):
    span = {
        "scope": {"name": "unqualified-sdk", "version": "1.0"},
        "attributes": {
            key: kind,
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "synthetic-model",
            "gen_ai.system": "openai",
            "gen_ai.prompt.0.role": "user",
            "gen_ai.prompt.0.content": "synthetic input",
            "gen_ai.completion.0.role": "assistant",
            "gen_ai.completion.0.content": "synthetic output",
            "gen_ai.usage.input_tokens": 10,
            "gen_ai.usage.output_tokens": 5,
        },
    }
    # Some explicit convention markers route through their own adapters. Check
    # both the changed adapter and the actual registry path.
    attrs = OtelGenAIAdapter().normalize(dict(span["attributes"]))
    assert attrs[SpanAttributes.SPAN_KIND] == "LLM"
    assert json.loads(attrs["input.value"])[0]["content"] == "synthetic input"
    assert json.loads(attrs["output.value"])["content"] == "synthetic output"
    assert attrs[SpanAttributes.RAW_INPUT][0]["content"] == "synthetic input"
    assert attrs[SpanAttributes.RAW_OUTPUT]["content"] == "synthetic output"
    assert attrs[SpanAttributes.LLM_MODEL_NAME] == "synthetic-model"
    assert attrs[SpanAttributes.LLM_TOKEN_COUNT_PROMPT] == 10
    assert attrs[SpanAttributes.LLM_TOKEN_COUNT_COMPLETION] == 5
    if key in ("llm.request.type", "fi.span.kind", "gen_ai.span.kind"):
        normalize_span_attributes([span])
        assert (
            json.loads(span["attributes"]["input.value"])[0]["content"]
            == "synthetic input"
        )
        assert span["attributes"][SpanAttributes.LLM_TOKEN_COUNT_PROMPT] == 10


@pytest.mark.parametrize("kind", ["TOOL", "chain", "AGENT", "embedding", "custom_kind"])
def test_explicit_non_llm_kind_beats_operation_and_model(kind):
    attrs = OtelGenAIAdapter().normalize(
        {
            "fi.span.kind": kind,
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "synthetic-model",
            "gen_ai.prompt.0.content": "synthetic input",
            "gen_ai.completion.0.content": "synthetic output",
        }
    )
    assert attrs[SpanAttributes.SPAN_KIND] != "LLM"
    assert "input.value" not in attrs
    assert "output.value" not in attrs
    assert SpanAttributes.RAW_INPUT not in attrs
    assert SpanAttributes.LLM_MODEL_NAME not in attrs


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_token_count_drops_only_that_field(bad):
    attrs = OtelGenAIAdapter().normalize(
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "synthetic-model",
            "gen_ai.usage.input_tokens": bad,
            "gen_ai.usage.output_tokens": 5,
            "gen_ai.usage.total_tokens": bad,
        }
    )

    assert SpanAttributes.LLM_TOKEN_COUNT_PROMPT not in attrs
    assert attrs["gen_ai.usage.input_tokens"] is None
    assert attrs[SpanAttributes.LLM_TOKEN_COUNT_COMPLETION] == 5
    assert SpanAttributes.LLM_TOKEN_COUNT_TOTAL not in attrs
    assert attrs["gen_ai.usage.total_tokens"] is None


def test_non_numeric_usage_raises_without_quoting_value():
    secret = "raw-usage-token-secret"
    with pytest.raises(NumberFieldError) as raised:
        OtelGenAIAdapter().normalize(
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": "synthetic-model",
                "gen_ai.usage.input_tokens": secret,
            }
        )

    assert str(raised.value) == "prompt_tokens must be a number"
    assert raised.value.__cause__ is None
    assert secret not in str(raised.value)


def test_nonfinite_primary_usage_alias_falls_back_to_valid_alias():
    attrs = OtelGenAIAdapter().normalize(
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "synthetic-model",
            "gen_ai.usage.input_tokens": float("nan"),
            "gen_ai.usage.prompt_tokens": 12,
            "gen_ai.usage.output_tokens": float("inf"),
            "gen_ai.usage.completion_tokens": 5,
        }
    )

    assert attrs[SpanAttributes.LLM_TOKEN_COUNT_PROMPT] == 12
    assert attrs[SpanAttributes.LLM_TOKEN_COUNT_COMPLETION] == 5
    assert attrs[SpanAttributes.LLM_TOKEN_COUNT_TOTAL] == 17
    assert DROPPED_TOKEN_COUNT_KEY not in attrs


@pytest.mark.parametrize("bad_kind", [float("nan"), 123, True])
def test_non_text_fi_span_kind_falls_through_to_gen_ai_span_kind(bad_kind):
    attrs = OtelGenAIAdapter().normalize(
        {
            "fi.span.kind": bad_kind,
            "gen_ai.span.kind": "TOOL",
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "synthetic-model",
        }
    )

    assert attrs[SpanAttributes.SPAN_KIND] == "TOOL"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_set_tool_io_with_nan(bad):
    scalar_attrs: dict[str, object] = {}
    _set_tool_io(scalar_attrs, "input", bad)
    assert isinstance(scalar_attrs["input.value"], float)
    assert not math.isfinite(scalar_attrs["input.value"])
    assert scalar_attrs["input.mime_type"] == "text/plain"


def test_native_input_malformed_tool_call_function():
    attrs = OtelGenAIAdapter().normalize(
        {
            "fi.normalization.profile": "anthropic-csharp-native-12.56-13.3",
            "gen_ai.operation.name": "chat",
            "gen_ai.input.messages": (
                '[{"role": "assistant", '
                '"tool_calls": [{"id": "c1", "function": "lookup"}]}]'
            ),
        }
    )

    assert attrs["llm.input_messages.0.message.tool_calls.0.tool_call.id"] == "c1"
    assert (
        "llm.input_messages.0.message.tool_calls.0.tool_call.function.name"
        not in attrs
    )

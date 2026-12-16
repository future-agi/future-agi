"""Unit tests for LangfuseAdapter level/status and trace-level field mappings."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.adapters.langfuse import LangfuseAdapter
from tracer.utils.otel import _convert_single_span
from tracer.utils.trace_ingestion import _parse_otel_request


@pytest.fixture
def adapter():
    return LangfuseAdapter()


def _otlp_kv(key: str, value: str) -> dict:
    return {"key": key, "value": {"stringValue": value}}


def _convert_langfuse_otlp_span(
    attrs: dict[str, str],
    *,
    name: str = "openai-chat",
    status: dict | None = None,
    parent_span_id: str | None = "fedcba9876543210",
) -> dict:
    span = {
        "trace_id": "0123456789abcdef0123456789abcdef",
        "span_id": "0123456789abcdef",
        "name": name,
        "start_time_unix_nano": "1792024600000000000",
        "end_time_unix_nano": "1792024601000000000",
        "status": status or {"code": "STATUS_CODE_UNSET"},
        "attributes": [_otlp_kv(k, v) for k, v in attrs.items()],
        "events": [],
    }
    if parent_span_id is not None:
        span["parent_span_id"] = parent_span_id

    payload = {
        "resource_spans": [
            {
                "resource": {
                    "attributes": [
                        _otlp_kv("project_name", "langfuse-test"),
                        _otlp_kv("project_type", "observe"),
                    ]
                },
                "scope_spans": [{"scope": {"name": "langfuse-sdk"}, "spans": [span]}],
            }
        ]
    }
    spans = _parse_otel_request(payload)
    normalize_span_attributes(spans)
    project = SimpleNamespace(id="synthetic-project")
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        converted = _convert_single_span(
            spans[0],
            {("langfuse-test", "synthetic-org", "observe"): project},
            {},
            "synthetic-org",
        )
    return converted["observation_span"]


# ---------------------------------------------------------------------------
# normalize() — observation level and status message
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestLangfuseLevelAndStatus:
    def test_error_level_maps_to_error_status(self, adapter, langfuse_generation_attrs):
        attrs = {**langfuse_generation_attrs, "langfuse.observation.level": "ERROR"}
        result = adapter.normalize(attrs)
        assert result["otel.status_code"] == "ERROR"
        assert not any(k.startswith("langfuse.") for k in result)

    @pytest.mark.parametrize(
        "level", ["DEFAULT", "DEBUG", "WARNING", "default", "warning"]
    )
    def test_non_error_levels_map_to_ok_status(
        self, adapter, langfuse_chain_attrs, level
    ):
        attrs = {**langfuse_chain_attrs, "langfuse.observation.level": level}
        result = adapter.normalize(attrs)
        assert result["otel.status_code"] == "OK"
        assert not any(k.startswith("langfuse.") for k in result)

    def test_unknown_level_maps_to_unset_status(self, adapter, langfuse_chain_attrs):
        attrs = {**langfuse_chain_attrs, "langfuse.observation.level": "INFO"}
        result = adapter.normalize(attrs)
        assert result["otel.status_code"] == "UNSET"
        assert not any(k.startswith("langfuse.") for k in result)

    def test_error_level_with_status_message_sets_description_and_error_message(
        self, adapter, langfuse_generation_attrs
    ):
        attrs = {
            **langfuse_generation_attrs,
            "langfuse.observation.level": "ERROR",
            "langfuse.observation.status_message": "Rate limit exceeded",
        }
        result = adapter.normalize(attrs)
        assert result["otel.status_code"] == "ERROR"
        assert result["otel.status_description"] == "Rate limit exceeded"
        assert result["error.message"] == "Rate limit exceeded"
        assert not any(k.startswith("langfuse.") for k in result)

    def test_warning_level_with_status_message_sets_description_without_error_message(
        self, adapter, langfuse_chain_attrs
    ):
        attrs = {
            **langfuse_chain_attrs,
            "langfuse.observation.level": "WARNING",
            "langfuse.observation.status_message": "Approaching rate limit",
        }
        result = adapter.normalize(attrs)
        assert result["otel.status_code"] == "OK"
        assert result["otel.status_description"] == "Approaching rate limit"
        assert "error.message" not in result
        assert not any(k.startswith("langfuse.") for k in result)


# ---------------------------------------------------------------------------
# normalize_span_attributes() — status and status_message propagation
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestLangfuseStatusPropagation:
    def test_level_and_status_message_propagate_to_converted_span(
        self, langfuse_generation_attrs
    ):
        attrs = {
            **langfuse_generation_attrs,
            "langfuse.observation.level": "ERROR",
            "langfuse.observation.status_message": "Upstream timeout",
        }
        row = _convert_langfuse_otlp_span(attrs)
        assert row["status"] == "ERROR"
        assert row["status_message"] == "Upstream timeout"
        assert row["span_attributes"]["otel.status_code"] == "ERROR"
        assert row["span_attributes"]["otel.status_description"] == "Upstream timeout"
        assert row["span_attributes"]["error.message"] == "Upstream timeout"
        assert not any(k.startswith("langfuse.") for k in row["span_attributes"])

    def test_error_level_escalates_ok_status_without_downgrading_existing_error(
        self, langfuse_chain_attrs
    ):
        escalated = {
            "status": "OK",
            "status_message": None,
            "attributes": {
                **langfuse_chain_attrs,
                "langfuse.observation.level": "ERROR",
                "langfuse.observation.status_message": "Validation failed",
            },
        }
        preserved = {
            "status": "ERROR",
            "status_message": "Native span error",
            "attributes": {
                **langfuse_chain_attrs,
                "langfuse.observation.level": "DEFAULT",
                "langfuse.observation.status_message": "Fallback note",
            },
        }
        normalize_span_attributes([escalated, preserved])

        assert escalated["status"] == "ERROR"
        assert escalated["status_message"] == "Validation failed"
        assert preserved["status"] == "ERROR"
        assert preserved["status_message"] == "Native span error"


# ---------------------------------------------------------------------------
# normalize() — trace-level input, output, and metadata fallbacks
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestLangfuseTraceFallbackFields:
    def test_trace_input_and_output_map_when_observation_io_absent(self, adapter):
        attrs = {
            "langfuse.observation.type": "span",
            "langfuse.trace.input": json.dumps({"question": "hello"}),
            "langfuse.trace.output": json.dumps({"answer": "world"}),
        }
        result = adapter.normalize(attrs)
        assert json.loads(result["input.value"]) == {"question": "hello"}
        assert result["input.mime_type"] == "application/json"
        assert json.loads(result["output.value"]) == {"answer": "world"}
        assert result["output.mime_type"] == "application/json"
        assert not any(k.startswith("langfuse.") for k in result)

    def test_observation_input_wins_while_trace_output_fills_missing_output(
        self, adapter
    ):
        attrs = {
            "langfuse.observation.type": "span",
            "langfuse.observation.input": json.dumps({"query": "from-observation"}),
            "langfuse.trace.input": json.dumps({"query": "from-trace"}),
            "langfuse.trace.output": json.dumps({"answer": "from-trace"}),
        }
        result = adapter.normalize(attrs)
        assert json.loads(result["input.value"]) == {"query": "from-observation"}
        assert json.loads(result["output.value"]) == {"answer": "from-trace"}
        assert not any(k.startswith("langfuse.") for k in result)

    def test_trace_metadata_maps_from_json_and_flattened_keys(self, adapter):
        from_json = adapter.normalize(
            {
                "langfuse.observation.type": "span",
                "langfuse.trace.metadata": json.dumps({"env": "prod", "tier": "pro"}),
            }
        )
        assert from_json["metadata"] == {"env": "prod", "tier": "pro"}
        assert not any(k.startswith("langfuse.") for k in from_json)

        from_flat = adapter.normalize(
            {
                "langfuse.observation.type": "span",
                "langfuse.trace.metadata.env": "prod",
                "langfuse.trace.metadata.region": "us",
            }
        )
        assert from_flat["metadata"] == {"env": "prod", "region": "us"}
        assert not any(k.startswith("langfuse.") for k in from_flat)

    def test_observation_metadata_merges_over_trace_metadata(
        self, adapter, langfuse_chain_attrs
    ):
        attrs = {
            **langfuse_chain_attrs,
            "langfuse.trace.metadata": json.dumps(
                {"pipeline": "trace-level", "env": "prod"}
            ),
        }
        result = adapter.normalize(attrs)
        assert result["metadata"] == {"pipeline": "test", "env": "prod"}
        assert not any(k.startswith("langfuse.") for k in result)

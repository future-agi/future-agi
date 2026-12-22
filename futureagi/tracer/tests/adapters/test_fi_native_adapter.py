"""Unit tests for FiNativeAdapter."""

import pytest

from tracer.utils.adapters.fi_native import FiNativeAdapter


@pytest.fixture
def adapter():
    return FiNativeAdapter()


@pytest.mark.unit
class TestFiNativeDetect:
    def test_detect_with_fi_span_kind(self, adapter):
        assert adapter.detect({"fi.span.kind": "LLM"}) is True

    def test_detect_without_fi_span_kind(self, adapter):
        assert adapter.detect({"llm.model_name": "gpt-4"}) is False

    def test_detect_empty(self, adapter):
        assert adapter.detect({}) is False


@pytest.mark.unit
class TestFiNativeNormalize:
    def test_passthrough_preserves_all_attributes(self, adapter, fi_native_llm_attrs):
        original_keys = set(fi_native_llm_attrs.keys())
        result = adapter.normalize(fi_native_llm_attrs)
        # All original keys preserved
        for key in original_keys:
            assert key in result

    def test_sets_trace_source(self, adapter, fi_native_llm_attrs):
        result = adapter.normalize(fi_native_llm_attrs)
        assert result["gen_ai.trace.source"] == "traceai"

    def test_preserves_llm_attributes(self, adapter, fi_native_llm_attrs):
        result = adapter.normalize(fi_native_llm_attrs)
        assert result["llm.model_name"] == "gpt-4o-mini"
        assert result["llm.token_count.prompt"] == 22
        assert result["llm.token_count.completion"] == 4
        assert result["llm.token_count.total"] == 26

    def test_preserves_io(self, adapter, fi_native_llm_attrs):
        result = adapter.normalize(fi_native_llm_attrs)
        assert "input.value" in result
        assert "output.value" in result

    def test_source_name(self, adapter):
        assert adapter.source_name == "traceai"

    def test_normalizes_fi_span_kind_to_gen_ai_span_kind(self, adapter):
        attrs = {"fi.span.kind": "CHAIN", "input.value": "hello"}
        result = adapter.normalize(attrs)
        assert result["gen_ai.span.kind"] == "CHAIN"
        assert result["fi.span.kind"] == "CHAIN"
        assert result["input.mime_type"] == "text/plain"

    def test_does_not_overwrite_existing_gen_ai_span_kind(self, adapter):
        attrs = {"fi.span.kind": "CHAIN", "gen_ai.span.kind": "AGENT"}
        result = adapter.normalize(attrs)
        assert result["gen_ai.span.kind"] == "AGENT"

    def test_normalizes_legacy_fi_llm_io_to_standard_io(self, adapter):
        attrs = {
            "fi.span.kind": "TOOL",
            "fi.llm.input": '{"query": "weather"}',
            "fi.llm.output": "sunny",
        }
        result = adapter.normalize(attrs)
        assert result["input.value"] == '{"query": "weather"}'
        assert result["input.mime_type"] == "application/json"
        assert result["output.value"] == "sunny"
        assert result["output.mime_type"] == "text/plain"

    def test_does_not_overwrite_existing_standard_io(self, adapter):
        attrs = {
            "fi.span.kind": "CHAIN",
            "fi.llm.input": "legacy-in",
            "input.value": "standard-in",
            "fi.llm.output": "legacy-out",
            "output.value": '{"ok": true}',
        }
        result = adapter.normalize(attrs)
        assert result["input.value"] == "standard-in"
        assert result["input.mime_type"] == "text/plain"
        assert result["output.value"] == '{"ok": true}'
        assert result["output.mime_type"] == "application/json"

    def test_huge_numeric_input_falls_back_to_text_plain_without_raising(self, adapter):
        attrs = {"fi.span.kind": "CHAIN", "input.value": "1" * 5000}
        result = adapter.normalize(attrs)
        assert result["input.mime_type"] == "text/plain"

    def test_deeply_nested_json_input_falls_back_to_text_plain_without_raising(
        self, adapter
    ):
        attrs = {
            "fi.span.kind": "CHAIN",
            "input.value": "[" * 100000 + "]" * 100000,
        }
        result = adapter.normalize(attrs)
        assert result["input.mime_type"] == "text/plain"

    def test_deeply_nested_legacy_fi_llm_input_does_not_raise(self, adapter):
        attrs = {
            "fi.span.kind": "CHAIN",
            "fi.llm.input": "[" * 700 + "1" + "]" * 700,
        }
        result = adapter.normalize(attrs)
        assert result["gen_ai.trace.source"] == "traceai"
        assert result["gen_ai.span.kind"] == "CHAIN"

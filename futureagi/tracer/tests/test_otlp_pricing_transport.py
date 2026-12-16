"""Exercise the production protobuf -> JSON -> normalized span -> price path."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from tracer.utils import otel
from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.trace_ingestion import _parse_otel_request


def resource(request):
    group = request.resource_spans.add()
    for key, value in (
        ("project_name", "test"),
        ("project_type", "observe"),
        ("service.name", "edge-drain"),
    ):
        group.resource.attributes.add(key=key).value.string_value = value
    return group


def token_span(group, model_type="string_value", model="chat"):
    span = group.scope_spans.add().spans.add(name="chat")
    setattr(span.attributes.add(key="gen_ai.request.model").value, model_type, model)
    span.attributes.add(key="gen_ai.usage.input_tokens").value.int_value = 10
    return span


def normalized_rows(request, catalog):
    if not isinstance(request, dict):
        request = MessageToDict(request, preserving_proto_field_name=True)
    spans = _parse_otel_request(request)
    normalize_span_attributes(spans)
    projects = {("test", "org", "observe"): SimpleNamespace(id="project")}
    with (
        patch.object(otel, "model_cost", {k: {} for k in catalog}),
        patch.object(
            otel,
            "cost_per_token",
            side_effect=lambda model, **_: (catalog[model], 0),
        ),
    ):
        return [
            otel._convert_single_span(s, projects, {}, "org")["observation_span"]
            for s in spans
        ]


@pytest.mark.parametrize(
    "kind,value,expected",
    [
        ("int_value", 123, 0),
        ("bytes_value", b"abc", 0),
        ("bool_value", True, 0),
        ("string_value", "123", 7),
    ],
)
def test_only_anyvalue_strings_can_name_priced_models(kind, value, expected):
    request = ExportTraceServiceRequest()
    token_span(resource(request), kind, value)
    # The protobuf JSON spellings of int64 and bytes are strings too. Neither
    # is a model ID; the actual string "123" must still be priceable.
    (row,) = normalized_rows(request, {"123": 7, "YWJj": 11})
    assert row["cost"] == expected
    assert row["prompt_tokens"] == 10


@pytest.mark.parametrize(
    "hint", ["trace.metadata.openrouter_generation", "span.metadata.openrouter.cost"]
)
def test_resource_route_is_derived_from_sibling_metadata_only(hint):
    request = ExportTraceServiceRequest()
    routed = resource(request)
    token_span(routed)
    # Metadata on a later sibling in a different scope applies to the child.
    routed.scope_spans.add().spans.add(name="root").attributes.add(
        key=hint
    ).value.bool_value = False

    direct = resource(request)
    token_span(direct).attributes.add(
        key="_openrouter_resource"
    ).value.bool_value = True
    # A local provider hint on another child must NOT route its siblings.
    token_span(direct).attributes.add(
        key="gen_ai.provider.name"
    ).value.string_value = "OpenRouter"
    data = MessageToDict(request, preserving_proto_field_name=True)
    # The compatibility JSON path does not re-parse unknown protobuf fields.
    data["resource_spans"][1]["scope_spans"][0]["spans"][0]["_openrouter_resource"] = (
        True
    )
    rows = normalized_rows(data, {"chat": 2, "openrouter/chat": 9})
    assert [row["cost"] for row in rows if row["name"] == "chat"] == [9, 2, 9]


def test_compat_json_null_attributes_are_an_empty_sibling():
    request = ExportTraceServiceRequest()
    group = resource(request)
    token_span(group)
    group.scope_spans.add().spans.add(name="empty")
    data = MessageToDict(request, preserving_proto_field_name=True)
    data["resource_spans"][0]["scope_spans"][1]["spans"][0]["attributes"] = None
    assert [r["cost"] for r in normalized_rows(data, {"chat": 2})] == [2, 0]


def test_integer_operation_name_does_not_break_genai_normalization():
    request = ExportTraceServiceRequest()
    span = token_span(resource(request))
    span.attributes.add(key="gen_ai.operation.name").value.int_value = 42

    (row,) = normalized_rows(request, {"chat": 2})
    assert row["cost"] == 2


def test_model_oneof_filter_only_applies_to_span_attributes():
    request = ExportTraceServiceRequest()
    group = resource(request)
    span = token_span(group, "bool_value", True)
    key = "gen_ai.request.model"
    for owner in (group.resource, span.events.add(name="meta"), span.links.add()):
        owner.attributes.add(key=key).value.bool_value = True

    (parsed,) = _parse_otel_request(
        MessageToDict(request, preserving_proto_field_name=True)
    )
    assert key not in parsed["attributes"]
    assert parsed["events"][0]["attributes"] == {key: True}
    assert parsed["links"][0]["attributes"] == {key: True}
    assert parsed["resource"]["attributes"][key] is True


@pytest.mark.parametrize(
    "model_kind,model,expected_cost",
    [
        ("string_value", "observed-chat", 9),
        ("int_value", 123, 2),  # Invalid Langfuse name: keep the embedding fallback.
    ],
)
def test_embedding_fallback_does_not_override_langfuse_model(
    model_kind, model, expected_cost
):
    request = ExportTraceServiceRequest()
    span = resource(request).scope_spans.add().spans.add(name="generation")
    attrs = span.attributes
    attrs.add(key="langfuse.observation.type").value.string_value = "generation"
    setattr(attrs.add(key="langfuse.observation.model.name").value, model_kind, model)
    attrs.add(
        key="langfuse.observation.usage_details"
    ).value.string_value = '{"input":10}'
    attrs.add(key="embedding.model_name").value.string_value = "embedding"

    (row,) = normalized_rows(request, {"observed-chat": 9, "embedding": 2, "123": 11})
    assert row["cost"] == expected_cost

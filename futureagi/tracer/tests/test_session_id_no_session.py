"""A ``session.id`` of "", 0, 0.0 or False means no session on every writer.

The collector applies the same rule (``normalization.NoSession``). Other
values, including the strings "0" and "false", stay sessions. Covers the
shared predicate, the OTLP parse step (where int64 values arrive as strings),
the bulk converter + session resolver, and the single-span writer.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import structlog.testing

from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.utils.otel import (
    _convert_single_span,
    is_no_session,
    session_name_from_attributes,
)
from tracer.utils.trace_ingestion import _parse_otel_request, _resolve_session_ids

NO_SESSION_VALUES = [
    pytest.param(None, id="none"),
    pytest.param("", id="empty-string"),
    pytest.param(0, id="int-zero"),
    pytest.param(0.0, id="float-zero"),
    pytest.param(-0.0, id="float-negative-zero"),
    pytest.param(False, id="false"),
    pytest.param(b"", id="empty-bytes"),
    pytest.param([], id="empty-list"),
    pytest.param(["sess-123"], id="list"),
    pytest.param((), id="empty-tuple"),
    pytest.param({}, id="empty-dict"),
    pytest.param({"id": "sess-123"}, id="dict"),
]

SESSION_VALUES = [
    pytest.param("sess-123", id="normal-id"),
    pytest.param("0", id="string-zero"),
    pytest.param("false", id="string-false"),
    pytest.param(" ", id="whitespace"),
    pytest.param(42, id="int-non-zero"),
    pytest.param(1.5, id="float-non-zero"),
    pytest.param(True, id="true"),
]


# ── shared predicate ────────────────────────────────────────────────────────
@pytest.mark.parametrize("value", NO_SESSION_VALUES)
def test_is_no_session_true(value):
    assert is_no_session(value) is True


@pytest.mark.parametrize("value", SESSION_VALUES)
def test_is_no_session_false(value):
    assert is_no_session(value) is False


@pytest.mark.parametrize(
    "value, type_name",
    [
        pytest.param(["sess-123"], "list", id="list"),
        pytest.param({"id": "sess-123"}, "dict", id="dict"),
    ],
)
def test_is_no_session_warns_for_lists_and_maps(value, type_name):
    with structlog.testing.capture_logs() as records:
        assert is_no_session(value) is True
    warnings = [r for r in records if r["event"] == "session_id_not_scalar"]
    assert len(warnings) == 1
    assert warnings[0]["value_type"] == type_name
    assert warnings[0]["log_level"] == "warning"


def test_is_no_session_scalar_does_not_warn():
    with structlog.testing.capture_logs() as records:
        is_no_session("")
        is_no_session("sess-123")
        is_no_session(0)
    assert not [r for r in records if r["event"] == "session_id_not_scalar"]


@pytest.mark.parametrize("value", NO_SESSION_VALUES)
def test_session_name_from_attributes_no_session(value):
    assert session_name_from_attributes({"session.id": value}) is None


def test_session_name_from_attributes_absent():
    assert session_name_from_attributes({}) is None


@pytest.mark.parametrize("value", SESSION_VALUES)
def test_session_name_from_attributes_keeps_value(value):
    assert session_name_from_attributes({"session.id": value}) == value


# ── OTLP parse + bulk converter + session resolver ──────────────────────────
def _payload(session_value: dict | None) -> dict:
    attributes = [
        {"key": "fi.span.kind", "value": {"string_value": "LLM"}},
        {"key": "input.value", "value": {"string_value": "hello"}},
        {"key": "output.value", "value": {"string_value": "world"}},
    ]
    if session_value is not None:
        attributes.append({"key": "session.id", "value": session_value})
    return {
        "resource_spans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "project_name", "value": {"string_value": "test"}},
                        {"key": "project_type", "value": {"string_value": "observe"}},
                    ]
                },
                "scope_spans": [
                    {
                        "scope": {},
                        "spans": [
                            {
                                "trace_id": "0123456789abcdef0123456789abcdef",
                                "span_id": "0000000000000001",
                                "name": "llm",
                                "start_time_unix_nano": "1792024600000000000",
                                "end_time_unix_nano": "1792024601000000000",
                                "attributes": attributes,
                            }
                        ],
                    }
                ],
            }
        ]
    }


# int64 arrives as a string from MessageToDict / OTLP JSON, or as a number.
TYPED_NO_SESSION = [
    pytest.param({"string_value": ""}, id="string-empty"),
    pytest.param({"int_value": "0"}, id="int-zero-as-string"),
    pytest.param({"int_value": 0}, id="int-zero"),
    pytest.param({"intValue": "0"}, id="camel-int-zero"),
    pytest.param({"double_value": 0.0}, id="double-zero"),
    pytest.param({"double_value": -0.0}, id="double-negative-zero"),
    pytest.param({"bool_value": False}, id="bool-false"),
    pytest.param(
        {"array_value": {"values": [{"string_value": "sess-123"}]}}, id="array"
    ),
    pytest.param(
        {
            "kvlist_value": {
                "values": [{"key": "id", "value": {"string_value": "sess-123"}}]
            }
        },
        id="kvlist",
    ),
]

TYPED_SESSION = [
    pytest.param({"string_value": "sess-123"}, "sess-123", id="string-id"),
    pytest.param({"string_value": "0"}, "0", id="string-zero"),
    pytest.param({"string_value": "false"}, "false", id="string-false"),
    pytest.param({"int_value": "42"}, "42", id="int-non-zero-as-string"),
]


def _convert(parsed: list[dict]) -> list[dict]:
    project = SimpleNamespace(id=uuid.uuid4(), trace_type="observe")
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        return [
            _convert_single_span(span, {("test", "org", "observe"): project}, {}, "org")
            for span in parsed
        ]


@pytest.mark.parametrize("session_value", TYPED_NO_SESSION)
def test_bulk_path_no_session(session_value):
    parsed = _parse_otel_request(_payload(session_value))
    assert session_name_from_attributes(parsed[0]["attributes"]) is None

    converted = _convert(parsed)
    assert converted[0]["session_name"] is None

    session_map, curated = _resolve_session_ids(converted)
    assert session_map == {}
    assert curated == []


def test_bulk_path_list_session_does_not_fail_the_batch():
    no_session = _convert(
        _parse_otel_request(
            _payload({"array_value": {"values": [{"string_value": "x"}]}})
        )
    )
    with_session = _convert(_parse_otel_request(_payload({"string_value": "s-1"})))

    session_map, curated = _resolve_session_ids(no_session + with_session)

    assert no_session[0]["session_name"] is None
    assert len(session_map) == 1
    assert len(curated) == 1


def test_bulk_path_absent_session():
    converted = _convert(_parse_otel_request(_payload(None)))
    assert converted[0]["session_name"] is None


@pytest.mark.parametrize(("session_value", "name"), TYPED_SESSION)
def test_bulk_path_real_session_unchanged(session_value, name):
    parsed = _parse_otel_request(_payload(session_value))
    # Only an int 0 is restored; every other value keeps its parsed form.
    assert parsed[0]["attributes"]["session.id"] == name

    converted = _convert(parsed)
    assert converted[0]["session_name"] == name

    session_map, curated = _resolve_session_ids(converted)
    project_id = converted[0]["project"].id
    ts_id = deterministic_trace_session_id(project_id, name)
    assert session_map == {(name, project_id): ts_id}
    assert [c.external_session_id for c in curated] == [name]
    assert [c.trace_session_id for c in curated] == [ts_id]


def _parsed_protobuf(session_any_value: dict) -> list[dict]:
    """A protobuf OTLP export, read the way the ingestion task reads one."""
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
    from opentelemetry.proto.resource.v1.resource_pb2 import Resource
    from opentelemetry.proto.trace.v1.trace_pb2 import (
        ResourceSpans,
        ScopeSpans,
        Span,
    )

    from tracer.utils.parsers import deserialize_trace_payload

    def kv(key, **value):
        return KeyValue(key=key, value=AnyValue(**value))

    span = Span(
        trace_id=b"\x01" * 16,
        span_id=b"\x02" * 8,
        name="llm",
        start_time_unix_nano=1792024600000000000,
        end_time_unix_nano=1792024601000000000,
        attributes=[
            kv("fi.span.kind", string_value="LLM"),
            kv("session.id", **session_any_value),
        ],
    )
    resource = Resource(
        attributes=[
            kv("project_name", string_value="test"),
            kv("project_type", string_value="observe"),
        ],
    )
    request = ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(resource=resource, scope_spans=[ScopeSpans(spans=[span])])
        ],
    )
    payload = request.SerializeToString()
    return _parse_otel_request(deserialize_trace_payload(payload, "protobuf"))


@pytest.mark.parametrize(
    "session_any_value",
    [
        pytest.param({"string_value": ""}, id="string-empty"),
        pytest.param({"int_value": 0}, id="int-zero"),
        pytest.param({"double_value": 0.0}, id="double-zero"),
        pytest.param({"bool_value": False}, id="bool-false"),
    ],
)
def test_protobuf_payload_no_session(session_any_value):
    parsed = _parsed_protobuf(session_any_value)
    assert session_name_from_attributes(parsed[0]["attributes"]) is None


@pytest.mark.parametrize(
    ("session_any_value", "name"),
    [
        pytest.param({"string_value": "sess-123"}, "sess-123", id="string-id"),
        pytest.param({"string_value": "0"}, "0", id="string-zero"),
        pytest.param({"string_value": "false"}, "false", id="string-false"),
        pytest.param({"int_value": 42}, "42", id="int-non-zero"),
    ],
)
def test_protobuf_payload_real_session_unchanged(session_any_value, name):
    parsed = _parsed_protobuf(session_any_value)
    assert session_name_from_attributes(parsed[0]["attributes"]) == name


def test_parse_keeps_int_zero_as_int_for_session_id_only():
    payload = _payload({"int_value": "0"})
    attrs = payload["resource_spans"][0]["scope_spans"][0]["spans"][0]["attributes"]
    attrs.append({"key": "llm.token_count.prompt", "value": {"int_value": "0"}})
    parsed = _parse_otel_request(payload)
    assert parsed[0]["attributes"]["session.id"] == 0
    # Other int attributes keep the parsed string form.
    assert parsed[0]["attributes"]["llm.token_count.prompt"] == "0"


# ── single-span writer (create_otel_span) ───────────────────────────────────
class _FakeCHClient:
    def __init__(self):
        self.inserts: list[tuple] = []

    def insert(self, table, rows, column_names=None):
        self.inserts.append((table, rows, column_names))

    def close(self):
        pass


@pytest.fixture
def fake_ch(monkeypatch):
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "true")
    fake = _FakeCHClient()
    import tracer.services.clickhouse.v2.curated_writer as cw
    import tracer.services.clickhouse.v2.trace_writer as tw

    monkeypatch.setattr(cw, "_get_client", lambda: fake)
    monkeypatch.setattr(tw, "_get_client", lambda: fake)
    return fake


def _ingest_single(project, org_id, workspace_id, capture, session_value):
    from tracer.utils.create_otel_span import create_single_otel_span

    data = {
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex,
        "parent_id": None,
        "name": "root-span",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {
            "fi.span.kind": "LLM",
            "input.value": "hello",
            "output.value": "world",
            "session.id": session_value,
        },
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }
    with capture(execute=True):
        return create_single_otel_span(data, org_id, None, workspace_id=workspace_id)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "session_value",
    [
        pytest.param("", id="empty-string"),
        pytest.param(0, id="int-zero"),
        pytest.param(0.0, id="float-zero"),
        pytest.param(False, id="false"),
    ],
)
def test_single_span_no_session(
    session_value,
    observe_project,
    organization,
    workspace,
    fake_ch,
    django_capture_on_commit_callbacks,
):
    span = _ingest_single(
        observe_project,
        str(organization.id),
        str(workspace.id),
        django_capture_on_commit_callbacks,
        session_value,
    )
    trace = Trace.objects.get(id=span.trace_id)
    assert trace.session_id is None
    tables = {t for (t, _r, _c) in fake_ch.inserts}
    assert "trace_sessions" not in tables, tables


@pytest.mark.django_db
@pytest.mark.parametrize(
    "session_value",
    [
        pytest.param("sess-real", id="normal-id"),
        pytest.param("0", id="string-zero"),
        pytest.param("false", id="string-false"),
    ],
)
def test_single_span_real_session_unchanged(
    session_value,
    observe_project,
    organization,
    workspace,
    fake_ch,
    django_capture_on_commit_callbacks,
):
    span = _ingest_single(
        observe_project,
        str(organization.id),
        str(workspace.id),
        django_capture_on_commit_callbacks,
        session_value,
    )
    trace = Trace.objects.get(id=span.trace_id)
    ts_id = deterministic_trace_session_id(observe_project.id, session_value)
    assert str(trace.session_id) == str(ts_id), (trace.session_id, ts_id)
    tables = {t for (t, _r, _c) in fake_ch.inserts}
    assert "trace_sessions" in tables, tables

"""Regression tests preserving non-finite ``fi.simulation.origin`` marks.

A span attribute whose value is a non-finite OTLP double (NaN, Infinity,
-Infinity) is scrubbed before PostgreSQL JSON serialization so COPY and ORM
writes never emit invalid bare JSON tokens. Ordinary attributes and run
references still serialize as ``null``, while the simulation origin mark
(flat ``fi.simulation.origin`` or nested ``{"fi": {"simulation": {"origin"}}}``)
keeps its canonical OTLP text (``"NaN"``, ``"Infinity"``, ``"-Infinity"``) so
the stored span stays marked across PostgreSQL, ClickHouse, and recording
visibility readers.
"""

import json
from unittest import mock

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from tracer.models.observation_span import ObservationSpan
from tracer.services.trajectdb.writers.adapter import split_attributes
from tracer.services.simulation_recordings import _mark_and_runs, spans_name_a_link
from tracer.services.simulation_visibility import is_marked_span_attributes
from tracer.utils import trace_ingestion
from tracer.utils.nonfinite_floats import sanitize_nonfinite_floats
from tracer.utils.otel import AttributeDecoder
from tracer.utils.parsers import deserialize_trace_payload
from tracer.utils.trace_ingestion import (
    _clear_nonfinite_floats,
    _convert_attributes,
    _convert_span_attributes,
    _parse_otel_request,
    _serialize_json_field_value,
)

NONFINITE_CASES = [
    (float("nan"), "NaN"),
    (float("inf"), "Infinity"),
    (float("-inf"), "-Infinity"),
]
NONFINITE_TEXT = ("NaN", "Infinity", "-Infinity")


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"Non-standard JSON token: {token}")


def _strict_loads(raw: str) -> dict:
    return json.loads(raw, parse_constant=_reject_json_constant)


def _copy_stored_row(monkeypatch: pytest.MonkeyPatch, span: ObservationSpan) -> dict:
    fake = mock.MagicMock()
    cursor = fake.cursor.return_value.__enter__.return_value
    write_row = cursor.copy.return_value.__enter__.return_value.write_row
    monkeypatch.setattr(trace_ingestion, "connection", fake)

    trace_ingestion._bulk_create_with_copy(ObservationSpan, [span])

    (row,), _ = write_row.call_args
    names = [field.attname for field in ObservationSpan._meta.concrete_fields]
    return dict(zip(names, row, strict=True))


def _protobuf_span_attributes(raw_value: float, *, nested: bool) -> dict:
    request = ExportTraceServiceRequest()
    resource_span = request.resource_spans.add()
    resource_attrs = resource_span.resource.attributes
    resource_attrs.add(key="project_name").value.string_value = "sim-proj"
    span = resource_span.scope_spans.add().spans.add(
        trace_id=bytes.fromhex("00112233445566778899aabbccddeeff"),
        span_id=bytes.fromhex("00f067aa0ba902b7"),
        name="simulated-call",
        start_time_unix_nano=1_700_000_000_000_000_000,
        end_time_unix_nano=1_700_000_001_000_000_000,
    )
    if nested:
        fi_kv = span.attributes.add(key="fi").value.kvlist_value
        sim_kv = fi_kv.values.add(key="simulation").value.kvlist_value
        sim_kv.values.add(key="origin").value.double_value = raw_value
        sim_kv.values.add(key="run_id").value.double_value = raw_value
    else:
        span.attributes.add(key="fi.simulation.origin").value.double_value = raw_value
        span.attributes.add(key="fi.simulation.run_id").value.double_value = raw_value
    span.attributes.add(key="score").value.double_value = raw_value

    request_data = deserialize_trace_payload(request.SerializeToString(), "protobuf")
    otel_spans = _parse_otel_request(request_data)
    return AttributeDecoder.parse_span_attributes(otel_spans[0]["attributes"])


class TestSanitizeSimulationOrigin:
    @pytest.mark.parametrize(("raw", "expected"), NONFINITE_CASES)
    def test_flat_origin_preserves_canonical_text_while_other_keys_become_none(
        self, raw, expected
    ):
        attrs = {
            "fi.simulation.origin": raw,
            "fi.simulation.run_id": raw,
            "fi.simulation.run_test_id": raw,
            "score": raw,
            "origin": raw,
        }

        sanitized = sanitize_nonfinite_floats(attrs)

        assert sanitized == {
            "fi.simulation.origin": expected,
            "fi.simulation.run_id": None,
            "fi.simulation.run_test_id": None,
            "score": None,
            "origin": None,
        }

    @pytest.mark.parametrize(("raw", "expected"), NONFINITE_CASES)
    def test_nested_origin_preserves_canonical_text_only_at_mark_path(
        self, raw, expected
    ):
        attrs = {
            "fi": {
                "simulation": {
                    "origin": raw,
                    "run_id": raw,
                },
                "other": {"origin": raw},
            },
            "other": {
                "fi.simulation.origin": raw,
                "origin": raw,
            },
            "items": [{"fi.simulation.origin": raw}],
        }

        sanitized = sanitize_nonfinite_floats(attrs)

        assert sanitized == {
            "fi": {
                "simulation": {
                    "origin": expected,
                    "run_id": None,
                },
                "other": {"origin": None},
            },
            "other": {
                "fi.simulation.origin": None,
                "origin": None,
            },
            "items": [{"fi.simulation.origin": None}],
        }

    def test_finite_and_string_origin_values_remain_unchanged(self):
        assert sanitize_nonfinite_floats({"fi.simulation.origin": "simulation"}) == {
            "fi.simulation.origin": "simulation"
        }
        assert sanitize_nonfinite_floats({"fi.simulation.origin": 1.5}) == {
            "fi.simulation.origin": 1.5
        }
        assert sanitize_nonfinite_floats({"fi.simulation.origin": 0.0}) == {
            "fi.simulation.origin": 0.0
        }
        assert sanitize_nonfinite_floats({"fi.simulation.origin": None}) == {
            "fi.simulation.origin": None
        }


class TestSimulationOriginIngestSerialization:
    @pytest.mark.parametrize("field_name", ["double_value", "doubleValue"])
    @pytest.mark.parametrize("expected", NONFINITE_TEXT)
    def test_otlp_span_attribute_serializes_as_strict_json_and_stays_marked(
        self, field_name, expected
    ):
        converted = _convert_span_attributes(
            [
                {"key": "fi.simulation.origin", "value": {field_name: expected}},
                {"key": "fi.simulation.run_id", "value": {field_name: expected}},
                {"key": "score", "value": {field_name: expected}},
            ]
        )

        serialized = _serialize_json_field_value(converted)
        assert serialized is not None
        stored = _strict_loads(serialized)

        assert stored == {
            "fi.simulation.origin": expected,
            "fi.simulation.run_id": None,
            "score": None,
        }
        assert _mark_and_runs(stored) == (True, set())
        assert spans_name_a_link([(stored, None)]) is True
        assert is_marked_span_attributes(stored) is True
        s_map, n_map, _b_map, overflow = split_attributes(stored)
        assert s_map["fi.simulation.origin"] == expected
        assert "fi.simulation.origin" not in n_map
        assert "fi.simulation.origin" not in overflow

    @pytest.mark.parametrize("expected", NONFINITE_TEXT)
    def test_nonfinite_origin_keeps_valid_run_reference(self, expected):
        run_id = "11111111-1111-4111-8111-111111111111"
        converted = _convert_span_attributes(
            [
                {"key": "fi.simulation.origin", "value": {"double_value": expected}},
                {"key": "fi.simulation.run_id", "value": {"string_value": run_id}},
            ]
        )

        serialized = _serialize_json_field_value(converted)
        assert serialized is not None
        stored = _strict_loads(serialized)

        assert _mark_and_runs(stored) == (True, {("run_id", run_id)})

    @pytest.mark.parametrize("expected", NONFINITE_TEXT)
    def test_raw_json_string_with_bare_nonfinite_origin_stays_marked(self, expected):
        raw_json = f'{{"fi.simulation.origin": {expected}, "score": {expected}}}'

        serialized = _serialize_json_field_value(raw_json)
        assert serialized is not None
        stored = _strict_loads(serialized)

        assert stored == {"fi.simulation.origin": expected, "score": None}
        assert _mark_and_runs(stored) == (True, set())
        assert is_marked_span_attributes(stored) is True

    @pytest.mark.parametrize("nested", [False, True], ids=["flat", "nested"])
    @pytest.mark.parametrize(("raw", "expected"), NONFINITE_CASES)
    def test_protobuf_copy_and_orm_paths_preserve_simulation_mark(
        self, monkeypatch, nested, raw, expected
    ):
        parsed_attrs = _protobuf_span_attributes(raw, nested=nested)
        expected_attrs = (
            {
                "fi": {"simulation": {"origin": expected, "run_id": None}},
                "score": None,
            }
            if nested
            else {
                "fi.simulation.origin": expected,
                "fi.simulation.run_id": None,
                "score": None,
            }
        )

        copy_span = ObservationSpan(
            id="00f067aa0ba902b7",
            name="simulated-call",
            span_attributes=parsed_attrs,
            eval_attributes=parsed_attrs,
        )
        stored_row = _copy_stored_row(monkeypatch, copy_span)
        copy_span_attrs = _strict_loads(stored_row["span_attributes"])
        copy_eval_attrs = _strict_loads(stored_row["eval_attributes"])
        assert copy_span_attrs == expected_attrs
        assert copy_eval_attrs == expected_attrs
        assert _mark_and_runs(copy_span_attrs) == (True, set())
        assert spans_name_a_link([(copy_span_attrs, None)]) is True

        orm_span = ObservationSpan(
            id="00f067aa0ba902b7",
            name="simulated-call",
            span_attributes=parsed_attrs,
            eval_attributes=parsed_attrs,
        )
        _clear_nonfinite_floats([orm_span])
        assert orm_span.span_attributes == expected_attrs
        assert orm_span.eval_attributes == expected_attrs
        assert _mark_and_runs(orm_span.span_attributes) == (True, set())
        assert spans_name_a_link([(orm_span.span_attributes, None)]) is True
        if not nested:
            assert is_marked_span_attributes(orm_span.span_attributes) is True
            s_map, n_map, _, overflow = split_attributes(orm_span.span_attributes)
            assert s_map["fi.simulation.origin"] == expected
            assert "fi.simulation.origin" not in n_map
            assert "fi.simulation.origin" not in overflow

    @pytest.mark.parametrize("expected", NONFINITE_TEXT)
    def test_resource_attribute_origin_remains_marked(self, expected):
        converted = _convert_attributes(
            [{"key": "fi.simulation.origin", "value": {"double_value": expected}}]
        )

        serialized = _serialize_json_field_value(converted)
        assert serialized is not None
        stored = _strict_loads(serialized)

        assert stored == {"fi.simulation.origin": expected}
        assert _mark_and_runs(stored) == (True, set())
        assert is_marked_span_attributes({}, stored) is True

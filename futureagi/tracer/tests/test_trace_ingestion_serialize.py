"""Unit tests for JSON-field serialization in trace ingestion.

Covers CORE-BACKEND-YQK: non-finite floats (Infinity/NaN) in span jsonb
fields broke the Postgres COPY ("invalid input syntax for type json /
Token 'Infinity' is invalid"). _serialize_json_field_value must scrub them
to null and never emit bare Infinity/NaN tokens, while leaving clean JSON
byte-identical.

Also covers span attributes sent as doubles that are not finite: conversion
reads them as floats, and the COPY and ORM rows have null for them. A session
id, a user id or a user id hash keeps the text. Code that reads such an
attribute as text reads a float as no text.
"""

import json
import math
from unittest import mock

import pytest

from tracer.models.observation_span import ObservationSpan
from tracer.utils import trace_ingestion
from tracer.utils.adapters.base import guess_provider
from tracer.utils.attribute_text import text_attribute
from tracer.utils.otel import (
    NumberFieldError,
    _as_count,
    calculate_cost_with_availability,
)
from tracer.utils.semantic_conventions import AttributeRegistry, get_attribute
from tracer.utils.trace_ingestion import (
    _clear_nonfinite_floats,
    _convert_attributes,
    _convert_span_attributes,
    _parse_otel_request,
    _sanitize_nonfinite_floats,
    _serialize_json_field_value,
)


class TestSanitizeNonFiniteFloats:
    def test_inf_and_nan_become_none(self):
        assert _sanitize_nonfinite_floats(float("inf")) is None
        assert _sanitize_nonfinite_floats(float("-inf")) is None
        assert _sanitize_nonfinite_floats(float("nan")) is None

    def test_finite_floats_unchanged(self):
        assert _sanitize_nonfinite_floats(3.5) == 3.5
        assert _sanitize_nonfinite_floats(0.0) == 0.0

    def test_recurses_dict_list_tuple(self):
        assert _sanitize_nonfinite_floats({"a": [{"b": float("inf")}]}) == {
            "a": [{"b": None}]
        }
        assert _sanitize_nonfinite_floats([1, float("nan"), 3]) == [1, None, 3]

    def test_non_floats_passthrough(self):
        assert _sanitize_nonfinite_floats("x") == "x"
        assert _sanitize_nonfinite_floats(7) == 7
        assert _sanitize_nonfinite_floats(None) is None


class TestSerializeJsonFieldValue:
    def test_none_passthrough(self):
        assert _serialize_json_field_value(None) is None

    def test_clean_json_string_unchanged(self):
        s = '{"a": 1, "b": [2, 3.5]}'
        assert _serialize_json_field_value(s) == s

    def test_dict_with_infinity_scrubbed_and_valid_json(self):
        out = _serialize_json_field_value({"request_id": float("inf"), "ok": 1})
        assert "Infinity" not in out
        assert json.loads(out) == {"request_id": None, "ok": 1}

    def test_dict_with_nan_scrubbed(self):
        out = _serialize_json_field_value({"x": float("nan")})
        assert json.loads(out)["x"] is None

    def test_json_string_containing_infinity_token_is_scrubbed(self):
        # The exact YQK shape: a JSON string whose value is the bare Infinity token.
        s = '{"request_id": Infinity, "name": "cartesia.tts.TTS"}'
        out = _serialize_json_field_value(s)
        assert "Infinity" not in out
        assert json.loads(out) == {"request_id": None, "name": "cartesia.tts.TTS"}

    def test_output_is_valid_postgres_json(self):
        # Whatever comes out must be parseable JSON (no bare NaN/Infinity tokens).
        for val in [{"a": float("inf")}, [float("nan")], {"n": {"m": float("-inf")}}]:
            out = _serialize_json_field_value(val)
            json.loads(out)  # must not raise

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("NaN", "NaN"),
            ("1e309", "1e309"),
            ('{"a": NaN}', '{"a": NaN}'),
            ('{"a": 1}', '{"a": 1}'),
            ("a\x00b", "ab"),
        ],
    )
    def test_literal_string_mode_encodes_string_as_json_string(self, text, expected):
        out = _serialize_json_field_value(text, parse_json_str=False)
        assert json.loads(out) == expected


NONFINITE_TEXT = ["NaN", "Infinity", "-Infinity"]
# The span attributes a session id or an end user's ids are read from.
IDENTIFIER_KEYS = [
    "session.id",
    "gen_ai.conversation.id",
    "user.id",
    "enduser.id",
    "langfuse.session.id",
    "langfuse.user.id",
    "user.id.hash",
]


def _pair(key, field, raw):
    """An OTLP key-value pair as ``MessageToDict`` or OTLP/JSON gives it."""
    return {"key": key, "value": {field: raw}}


class TestNonFiniteDoubleAttributes:
    """A span attribute sent as a double that is not finite arrives as the text
    "NaN", "Infinity" or "-Infinity" and is read back as a float. A session id,
    a user id or a user id hash keeps the text."""

    @pytest.mark.parametrize("field", ["double_value", "doubleValue"])
    @pytest.mark.parametrize("text", NONFINITE_TEXT)
    def test_the_double_is_a_float_and_stored_as_null(self, field, text):
        converted = _convert_span_attributes([_pair("score", field, text)])

        value = converted["score"]
        assert isinstance(value, float)
        assert repr(value) == repr(float(text))
        assert _sanitize_nonfinite_floats(converted) == {"score": None}

    @pytest.mark.parametrize("field", ["string_value", "stringValue"])
    @pytest.mark.parametrize("text", NONFINITE_TEXT)
    def test_a_string_with_that_text_stays_text(self, field, text):
        converted = _convert_span_attributes([_pair("note", field, text)])

        assert converted == {"note": text}

    def test_finite_doubles_and_ints_are_unchanged(self):
        converted = _convert_span_attributes(
            [
                _pair("ratio", "double_value", 1.5),
                _pair("offset", "doubleValue", -0.25),
                _pair("count", "int_value", "7"),
            ]
        )

        assert converted == {"ratio": 1.5, "offset": -0.25, "count": "7"}

    @pytest.mark.parametrize(
        "array,kvlist,double,string",
        [
            ("array_value", "kvlist_value", "double_value", "string_value"),
            ("arrayValue", "kvlistValue", "doubleValue", "stringValue"),
        ],
    )
    def test_arrays_and_kvlists_are_converted_throughout(
        self, array, kvlist, double, string
    ):
        mapping = {
            kvlist: {
                "values": [
                    _pair("score", double, "-Infinity"),
                    _pair("label", string, "Infinity"),
                ]
            }
        }
        values = [{double: "NaN"}, {double: 1.5}, mapping]
        converted = _convert_span_attributes(
            [{"key": "turns", "value": {array: {"values": values}}}]
        )

        nan, finite, nested = converted["turns"]
        assert math.isnan(nan)
        assert finite == 1.5
        assert nested == {"score": float("-inf"), "label": "Infinity"}
        assert _sanitize_nonfinite_floats(converted) == {
            "turns": [None, 1.5, {"score": None, "label": "Infinity"}]
        }

    def test_other_attribute_lists_keep_the_text(self):
        # Event, link and resource attributes are converted without
        # double_values.
        pairs = [_pair("score", "double_value", "NaN")]

        assert _convert_attributes(pairs) == {"score": "NaN"}
        assert _convert_attributes(pairs, int_values=True) == {"score": "NaN"}

    def test_the_identifier_keys_are_the_session_and_user_id_keys(self):
        assert trace_ingestion._IDENTIFIER_KEYS == frozenset(IDENTIFIER_KEYS)

    @pytest.mark.parametrize("key", IDENTIFIER_KEYS)
    @pytest.mark.parametrize("field", ["double_value", "doubleValue"])
    @pytest.mark.parametrize("text", NONFINITE_TEXT)
    def test_a_session_or_user_id_double_keeps_its_text(self, key, field, text):
        converted = _convert_span_attributes([_pair(key, field, text)])

        value = converted[key]
        assert isinstance(value, str)
        assert value == text
        assert converted == {key: text}

    @pytest.mark.parametrize("key", IDENTIFIER_KEYS)
    def test_the_last_usable_entry_of_a_repeated_id_is_kept(self, key):
        double = _pair(key, "double_value", "NaN")
        string = _pair(key, "string_value", "user-1")
        empty = {"key": key, "value": {}}

        assert _convert_span_attributes([double, string]) == {key: "user-1"}
        assert _convert_span_attributes([string, double]) == {key: "NaN"}
        assert _convert_span_attributes([string, double, empty]) == {key: "NaN"}

    def test_an_id_keeps_its_text_next_to_a_double_that_becomes_a_float(self):
        converted = _convert_span_attributes(
            [
                _pair("user.id", "double_value", "NaN"),
                _pair("score", "double_value", "NaN"),
            ]
        )

        assert converted["user.id"] == "NaN"
        assert math.isnan(converted["score"])

    @pytest.mark.parametrize("text", NONFINITE_TEXT)
    def test_a_token_count_is_not_a_number(self, text):
        attributes = _convert_span_attributes(
            [_pair("llm.token_count.prompt", "double_value", text)]
        )

        count = _as_count("prompt_tokens", get_attribute(attributes, "input_tokens"))
        assert count is None

    @pytest.mark.parametrize("bad", [True, False, -1, -0.5, 2**31, "2147483648"])
    def test_unusable_token_counts_are_dropped(self, bad):
        assert _as_count("prompt_tokens", bad) is None

    def test_valid_boundary_token_counts_and_non_numeric_rejection(self):
        assert _as_count("prompt_tokens", 0) == 0
        assert _as_count("prompt_tokens", 2**31 - 1) == 2**31 - 1
        with pytest.raises(NumberFieldError):
            _as_count("prompt_tokens", "not-a-number")

    @pytest.mark.parametrize("text", NONFINITE_TEXT)
    def test_a_reported_cost_is_absent(self, text):
        attributes = _convert_span_attributes(
            [_pair("gen_ai.cost.total", "double_value", text)]
        )

        cost = calculate_cost_with_availability(attributes, None, None, None)

        assert cost == (0, False)

    @pytest.mark.parametrize("text", NONFINITE_TEXT)
    def test_a_text_reader_reads_the_double_as_no_text(self, text):
        attributes = _convert_span_attributes(
            [
                _pair("fi.span.kind", "double_value", text),
                _pair("llm.model_name", "double_value", text),
            ]
        )

        kind = get_attribute(attributes, "span_kind")
        model = get_attribute(attributes, "model_name")
        assert text_attribute(kind) == ""
        assert AttributeRegistry.normalize_span_kind(kind) == "unknown"
        assert guess_provider(model) == ""

    def test_text_attribute_keeps_only_text(self):
        assert text_attribute("chat") == "chat"
        for value in (float("nan"), 1.5, 7, True, None, ["chat"], {"a": "b"}):
            assert text_attribute(value) == ""

    @pytest.mark.parametrize("key", IDENTIFIER_KEYS)
    @pytest.mark.parametrize(
        "raw_value,expected",
        [
            ({"double_value": float("inf")}, "Infinity"),
            ({"doubleValue": float("-inf")}, "-Infinity"),
            ({"double_value": float("nan")}, "NaN"),
            ({"string_value": float("nan")}, "NaN"),
            (float("nan"), "NaN"),
            (float("inf"), "Infinity"),
        ],
    )
    def test_json_decoded_nonfinite_identifiers_use_canonical_text(
        self, key, raw_value, expected
    ):
        converted = _convert_span_attributes([{"key": key, "value": raw_value}])

        assert converted[key] == expected

    def test_bare_nonfinite_values_outside_double_value_parse_safely(self):
        arr_values = [float("nan"), {"double_value": 1.5}]
        converted = _convert_span_attributes(
            [
                float("nan"),
                {"key": float("nan"), "value": {"string_value": "drop"}},
                {"key": "direct", "value": float("nan")},
                {"key": "arr", "value": {"array_value": {"values": arr_values}}},
                {"key": "arr_bare", "value": {"array_value": float("nan")}},
                {"key": "arr_nan", "value": {"array_value": {"values": float("nan")}}},
                {"key": "kv", "value": {"kvlist_value": float("inf")}},
                {"key": "kv_nan", "value": {"kvlist_value": {"values": float("nan")}}},
                {"key": "gen_ai.tool.call.arguments", "value": float("nan")},
            ]
        )

        assert all(isinstance(k, str) for k in converted)
        assert math.isnan(converted["direct"])
        assert math.isnan(converted["arr"][0])
        assert converted["arr"][1] == 1.5
        assert math.isnan(converted["arr_bare"])
        assert math.isnan(converted["arr_nan"])
        assert math.isinf(converted["kv"])
        assert converted["kv_nan"] == {}
        assert math.isnan(converted["gen_ai.tool.call.arguments"])
        assert _convert_span_attributes(float("nan")) == {}
        assert _convert_attributes(float("nan")) == {}

    def test_parse_otel_request_guards_bare_nan_in_span_envelope(self):
        request_data = {
            "resource_spans": [
                float("nan"),
                {
                    "resource": {
                        "attributes": [
                            _pair("project_name", "string_value", "proj"),
                            _pair("project_type", "string_value", "observe"),
                        ]
                    },
                    "scope_spans": [
                        float("nan"),
                        {
                            "scope": float("nan"),
                            "spans": [
                                float("nan"),
                                {
                                    "trace_id": "a" * 32,
                                    "span_id": "00f067aa0ba902b7",
                                    "parent_span_id": float("nan"),
                                    "name": float("nan"),
                                    "start_time_unix_nano": float("nan"),
                                    "end_time_unix_nano": float("inf"),
                                    "dropped_events_count": float("nan"),
                                    "dropped_links_count": float("nan"),
                                    "status": float("nan"),
                                    "events": [
                                        {
                                            "name": float("nan"),
                                            "time_unix_nano": float("nan"),
                                            "dropped_attributes_count": float("nan"),
                                            "attributes": float("nan"),
                                        }
                                    ],
                                    "links": float("nan"),
                                    "attributes": float("nan"),
                                },
                                {
                                    "trace_id": "b" * 32,
                                    "span_id": "00f067aa0ba902b8",
                                    "name": "events-nan",
                                    "start_time_unix_nano": 1,
                                    "end_time_unix_nano": 2,
                                    "status": {"code": [float("nan")]},
                                    "events": float("nan"),
                                    "links": [float("nan")],
                                    "attributes": [],
                                },
                            ],
                        },
                    ],
                },
                {
                    "resource": float("nan"),
                    "scope_spans": [
                        {
                            "spans": [
                                {
                                    "trace_id": "c" * 32,
                                    "span_id": "00f067aa0ba902b9",
                                    "name": "resource-nan",
                                    "status": {"code": float("nan")},
                                    "links": [
                                        {
                                            "trace_id": "d" * 32,
                                            "span_id": "00f067aa0ba902ba",
                                            "dropped_attributes_count": float("nan"),
                                        }
                                    ],
                                    "attributes": [
                                        {
                                            "key": "arr_bare",
                                            "value": {"array_value": float("nan")},
                                        }
                                    ],
                                }
                            ]
                        }
                    ],
                },
            ]
        }

        span, second, third = _parse_otel_request(request_data)
        assert span["name"] == ""
        assert span["parent_id"] is None
        assert span["start_time"] == 0
        assert span["end_time"] == 0
        assert span["dropped_events_count"] == 0
        assert span["dropped_links_count"] == 0
        assert span["status"] == "UNSET"
        assert span["attributes"] == {}
        assert span["links"] == []
        assert span["events"][0]["name"] is None
        assert span["events"][0]["timestamp"] is None
        assert span["events"][0]["dropped_attributes_count"] == 0
        assert span["events"][0]["attributes"] == {}
        assert second["name"] == "events-nan"
        assert second["status"] == "UNSET"
        assert second["events"] == []
        assert second["links"] == []
        assert third["resource"] == {"attributes": {}}
        assert third["status"] == "UNSET"
        assert third["links"][0]["dropped_attributes_count"] == 0
        assert math.isnan(third["attributes"]["arr_bare"])


def _span_with_nonfinite_floats():
    """An unsaved span with floats that are not finite in a text column and in
    JSON fields, next to finite and text values."""
    attributes = {"score": float("nan"), "note": "NaN", "ratio": 1.5}
    return ObservationSpan(
        id="00f067aa0ba902b7",
        name="chat",
        model=float("nan"),
        input=float("inf"),
        output=[float("-inf"), "text", 1.5],
        span_attributes=attributes,
        eval_attributes=attributes,
        cost=0.25,
    )


def test_orm_rows_get_null_for_nonfinite_floats():
    span = _span_with_nonfinite_floats()

    _clear_nonfinite_floats([span])

    expected = {"score": None, "note": "NaN", "ratio": 1.5}
    assert span.model is None
    assert span.input is None
    assert span.output == [None, "text", 1.5]
    assert span.span_attributes == expected
    assert span.eval_attributes == expected
    assert span.cost == 0.25
    assert span.name == "chat"


def test_copy_rows_get_null_for_nonfinite_floats(monkeypatch):
    fake = mock.MagicMock()
    cursor = fake.cursor.return_value.__enter__.return_value
    write_row = cursor.copy.return_value.__enter__.return_value.write_row
    monkeypatch.setattr(trace_ingestion, "connection", fake)

    trace_ingestion._bulk_create_with_copy(
        ObservationSpan, [_span_with_nonfinite_floats()]
    )

    (row,), _ = write_row.call_args
    names = [field.attname for field in ObservationSpan._meta.concrete_fields]
    stored = dict(zip(names, row, strict=True))
    assert stored["model"] is None
    assert json.loads(stored["input"]) is None
    assert json.loads(stored["output"]) == [None, "text", 1.5]
    expected = {"score": None, "note": "NaN", "ratio": 1.5}
    assert json.loads(stored["span_attributes"]) == expected
    assert stored["cost"] == 0.25
    assert stored["name"] == "chat"


def test_copy_keeps_io_strings_literal_while_parsing_metadata_json(monkeypatch):
    fake = mock.MagicMock()
    cursor = fake.cursor.return_value.__enter__.return_value
    write_row = cursor.copy.return_value.__enter__.return_value.write_row
    monkeypatch.setattr(trace_ingestion, "connection", fake)

    span = ObservationSpan(
        id="00f067aa0ba902b9",
        name="chat",
        input="NaN",
        output='{"a": NaN}',
        metadata='{"env": "prod"}',
    )
    trace_ingestion._bulk_create_with_copy(ObservationSpan, [span])

    (row,), _ = write_row.call_args
    names = [field.attname for field in ObservationSpan._meta.concrete_fields]
    stored = dict(zip(names, row, strict=True))
    assert json.loads(stored["input"]) == "NaN"
    assert json.loads(stored["output"]) == '{"a": NaN}'
    assert json.loads(stored["metadata"]) == {"env": "prod"}

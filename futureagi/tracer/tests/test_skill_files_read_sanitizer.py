"""File evidence keeps bounded integers, never names or emitter strings."""

import json
import time
import uuid
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_URL,
)
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.services.clickhouse.v2.adapter import adapt
from tracer.services.clickhouse.v2.span_reader import (
    chspan_to_annotation_source_dict,
    merge_span_attributes,
)
from tracer.services.simulation_recordings import PageRecordingGate, span_call_links
from tracer.tests.test_simulation_call_recordings import (
    METADATA_LINK_FORMS,
    _metadata_link,
    ch_span,
    linked_call,
)
from tracer.tests.test_voice_expected_source import CHILD, ROOT, render_call
from tracer.tests.test_voice_expected_source import span as voice_span
from tracer.utils.otel import (
    _convert_single_span,
    convert_otel_span_to_observation_span,
)
from tracer.utils.otlp_file_evidence import sanitize_otlp_json
from tracer.utils.skill_files_read import (
    DROPPED_COUNT_KEY,
    ORDINAL_KEY,
    RESERVED_KEY_MESSAGE,
    UNMANAGED_COUNT_KEY,
    events_as_sent,
    file_attributes_as_sent,
    nonspan_attributes,
    nonspan_attributes_as_sent,
    reserved,
    reserved_keys,
    sanitize_skill_files_read,
    stored_events,
    stored_file_attributes,
)
from tracer.utils.trace_ingestion import _convert_span_attributes, _parse_otel_request

PATHS = ["/Users/example/private/notes.md", "C:\\private\\notes.md", "refs/api.md"]


def test_namespace_is_allowlisted_without_changing_other_attributes():
    load = {"fi.skill.load.root_file": True}
    assert sanitize_skill_files_read(load) is load
    evidence = {
        ORDINAL_KEY: list(range(32)),
        UNMANAGED_COUNT_KEY: 2,
        DROPPED_COUNT_KEY: 0,
    }
    unknown = {
        "fi.skill.files_read": {"path": PATHS[0]},
        "fi.skill.files_read.name": PATHS[0],
        "fi.skill.files_read.ordinal.0": PATHS[0],
    }
    result = sanitize_skill_files_read({**load, **evidence, **unknown})
    assert result == {**load, **evidence}


# COPY drops NUL characters from jsonb keys, so each of these is stored inside
# the namespace and is matched as it is stored.
NUL_SPLIT_KEYS = [
    "fi.skill.files\x00_read.path",
    "\x00fi.skill.files_read.ordinal",
    "fi.skill.files_read\x00",
]


@pytest.mark.parametrize("key", NUL_SPLIT_KEYS)
def test_a_key_split_by_nul_characters_is_matched_as_stored(key):
    assert reserved(key)
    attributes = {key: PATHS[0], "normal": "kept"}
    assert sanitize_skill_files_read(attributes) == {"normal": "kept"}


def test_a_container_key_split_by_nul_characters_is_checked():
    attributes = {"fi.sk\x00ill": {"files_read": {"path": PATHS[0]}, "other": 1}}
    assert sanitize_skill_files_read(attributes) == {"fi.sk\x00ill": {"other": 1}}


@pytest.mark.parametrize(
    "bad",
    [[0, v] for v in [*PATHS, "1", True, -1, 1.0, 1_000_000]]
    + [list(range(33)), "[1]", {"0": 1}, 0, None],
)
def test_invalid_batch_is_dropped_without_losing_counts(bad):
    assert sanitize_skill_files_read({ORDINAL_KEY: bad, UNMANAGED_COUNT_KEY: 3}) == {
        UNMANAGED_COUNT_KEY: 3
    }


@pytest.mark.parametrize("bad", [True, -1, 2**31, "1", 1.5, *PATHS])
def test_invalid_counts_are_not_kept(bad):
    counts = {UNMANAGED_COUNT_KEY: bad, DROPPED_COUNT_KEY: bad}
    assert sanitize_skill_files_read(counts) == {}


@pytest.mark.parametrize(
    "fields", [("arrayValue", "intValue"), ("array_value", "int_value")]
)
def test_otlp_preserves_integer_type_before_sanitizing(fields):
    array, integer = fields

    def convert(item):
        return _convert_span_attributes(
            [
                {"key": ORDINAL_KEY, "value": {array: {"values": [item]}}},
                {"key": UNMANAGED_COUNT_KEY, "value": {integer: "3"}},
                {"key": "fi.skill.files_read.name", "value": {"stringValue": PATHS[0]}},
            ]
        )

    assert convert({integer: "2"}) == {ORDINAL_KEY: [2], UNMANAGED_COUNT_KEY: 3}
    assert convert({"stringValue": "2"}) == {UNMANAGED_COUNT_KEY: 3}


@pytest.mark.parametrize(
    "key", ["gen_ai.tool.call.arguments", "langfuse.observation.input"]
)
def test_tool_argument_entries_in_the_file_read_namespace_are_dropped(key):
    entries = [
        {"key": "fi.skill.files_read.path", "value": {"stringValue": PATHS[0]}},
        {"key": "fi.skill.files\x00_read.name", "value": {"stringValue": PATHS[0]}},
        {"key": "query", "value": {"stringValue": "kept"}},
    ]
    converted = _convert_span_attributes(
        [{"key": key, "value": {"kvlistValue": {"values": entries}}}]
    )
    assert converted[key] == {"query": "kept"}


def _ordinals(*values):
    return {"arrayValue": {"values": [{"intValue": v} for v in values]}}


@pytest.mark.parametrize(
    "invalid",
    [
        {"arrayValue": {"values": [{"stringValue": PATHS[0]}]}},
        {"stringValue": PATHS[0]},
        _ordinals(*[str(i) for i in range(33)]),
        PATHS[0],
        ["1"],
        {"arrayValue": "1"},
    ],
)
def test_a_repeated_file_evidence_key_keeps_its_last_usable_entry(invalid):
    """Valid then invalid: the invalid last entry drops the key; it never
    revives the earlier valid one, and no emitter text is kept."""
    counts = [
        {"key": UNMANAGED_COUNT_KEY, "value": {"intValue": "3"}},
        {"key": UNMANAGED_COUNT_KEY, "value": invalid},
    ]
    attrs = [
        {"key": ORDINAL_KEY, "value": _ordinals("1", "2")},
        {"key": ORDINAL_KEY, "value": invalid},
        *counts,
    ]
    converted = _convert_span_attributes(attrs)
    assert converted == {}
    assert PATHS[0] not in json.dumps(converted)

    # Invalid then valid: the valid last entry wins.
    assert _convert_span_attributes(list(reversed(attrs))) == {
        ORDINAL_KEY: [1, 2],
        UNMANAGED_COUNT_KEY: 3,
    }


@pytest.mark.parametrize("empty", [None, {}, [], ""])
def test_an_empty_repeated_file_evidence_entry_is_not_usable(empty):
    attrs = [
        {"key": ORDINAL_KEY, "value": _ordinals("4")},
        {"key": ORDINAL_KEY, "value": empty},
        {"key": DROPPED_COUNT_KEY, "value": {"intValue": "5"}},
        {"key": DROPPED_COUNT_KEY, "value": empty},
    ]
    assert _convert_span_attributes(attrs) == {ORDINAL_KEY: [4], DROPPED_COUNT_KEY: 5}


def test_reserved_keys_stay_out_of_non_span_attributes():
    span = {
        "trace_id": "AAAAAAAAAAAAAAAAAAAAAQ==",
        "span_id": "AAAAAAAAAAE=",
        "name": "s",
        "attributes": [{"key": ORDINAL_KEY, "value": _ordinals("1")}],
        "events": [
            {
                "name": "e",
                "attributes": [
                    {"key": ORDINAL_KEY, "value": _ordinals("1")},
                    {"key": "keep", "value": {"stringValue": "x"}},
                ],
            }
        ],
    }
    request = {
        "resource_spans": [
            {
                "resource": {
                    "attributes": [
                        {"key": UNMANAGED_COUNT_KEY, "value": {"intValue": "2"}},
                        {"key": "project_name", "value": {"stringValue": "p"}},
                    ]
                },
                "scope_spans": [{"spans": [span]}],
            }
        ]
    }
    (parsed,) = _parse_otel_request(request)
    assert parsed["attributes"] == {ORDINAL_KEY: [1]}
    assert parsed["resource"]["attributes"] == {"project_name": "p"}
    assert parsed["events"][0]["attributes"] == {"keep": "x"}


@pytest.mark.parametrize("camel", [False, True])
def test_json_queue_drops_rejected_evidence_and_nonspan_attributes(camel):
    resource_key, scope_key, array, integer = (
        ("resourceSpans", "scopeSpans", "arrayValue", "intValue")
        if camel
        else ("resource_spans", "scope_spans", "array_value", "int_value")
    )
    valid = {"key": ORDINAL_KEY, "value": {array: {"values": [{integer: "2"}]}}}
    private = {"key": "fi.skill.files_read.path", "value": {"string_value": PATHS[0]}}
    invalid = {"key": DROPPED_COUNT_KEY, "value": {integer: "0", "extra": PATHS[0]}}
    attrs = [valid, private, invalid]
    event = {"attributes": attrs}
    span = {"attributes": attrs, "events": [event], "links": [dict(event)]}
    scope = {"scope": dict(event), "spans": [span]}
    resource = {"resource": dict(event), scope_key: [scope]}
    payload = sanitize_otlp_json({resource_key: [resource]})
    assert PATHS[0] not in json.dumps(payload)
    assert span["attributes"] == [valid]
    for owner in (event, span["links"][0], resource["resource"], scope["scope"]):
        assert owner["attributes"] == []


def test_worker_strips_file_namespace_from_old_queued_resources_and_events():
    attrs = [
        {"key": UNMANAGED_COUNT_KEY, "value": {"int_value": "2"}},
        {"key": "fi.skill.files_read.sha256", "value": {"string_value": PATHS[0]}},
        {"key": "normal", "value": {"string_value": "kept"}},
    ]
    resource = {
        "resource": {"attributes": attrs},
        "scope_spans": [{"spans": [{"events": [{"attributes": attrs}]}]}],
    }
    [span] = _parse_otel_request({"resource_spans": [resource]})
    assert span["resource"]["attributes"] == {"normal": "kept"}
    assert span["events"][0]["attributes"] == {"normal": "kept"}


def _stored(attributes):
    span = {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "name": "skill.load",
        "scope": {"name": "futureagi.skills"},
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024600000000000,
        "status": "UNSET",
        "attributes": attributes,
    }
    org = "11111111-1111-4111-8111-111111111111"
    project = SimpleNamespace(
        id="44444444-4444-4444-8444-444444444444", trace_type="observe"
    )
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        row = _convert_single_span(span, {("test", org, "observe"): project}, {}, org)[
            "observation_span"
        ]
    ch = adapt({**row, "project_id": project.id})
    return row, ch


@pytest.mark.parametrize("as_text", [False, True])
def test_backfill_dead_letters_hold_no_file_read_evidence(as_text):
    from tracer.services.clickhouse.v2.backfill import _dead_letter_payload

    old = {
        "fi.skill.files_read.sha256": PATHS[0],
        ORDINAL_KEY: [1],
        UNMANAGED_COUNT_KEY: 2,
    }
    expected = {ORDINAL_KEY: [1], UNMANAGED_COUNT_KEY: 2}
    source = json.dumps(old) if as_text else old
    row = {
        "id": "dead-letter-row",
        "span_attributes": source,
        "eval_attributes": source,
        "resource_attributes": source,
        "span_events": [{"attributes": source}],
    }
    assert json.loads(_dead_letter_payload(row)) == {
        "id": "dead-letter-row",
        "span_attributes": expected,
        "eval_attributes": expected,
        "resource_attributes": {},
        "span_events": [{"attributes": {}}],
    }


@pytest.mark.parametrize("as_text", [False, True])
def test_historical_attributes_are_scrubbed_before_copy_and_display(as_text):
    old = {
        "fi.skill.files_read.sha256": PATHS[0],
        ORDINAL_KEY: [1],
        UNMANAGED_COUNT_KEY: 2,
    }
    expected = {ORDINAL_KEY: [1], UNMANAGED_COUNT_KEY: 2}
    source = json.dumps(old) if as_text else old
    fields = {
        "span_attributes": source,
        "eval_attributes": source,
        "resource_attributes": source,
        "span_events": [{"attributes": source}],
    }
    serializer = ObservationSpanSerializer()
    for span_attrs in (source, {}):
        obj = SimpleNamespace(span_attributes=span_attrs, eval_attributes=source)
        assert serializer.get_span_attributes(obj) == expected
    row, _ = _stored({})
    ch = adapt(
        {
            **row,
            "project_id": "44444444-4444-4444-8444-444444444444",
            **fields,
        }
    )
    assert json.loads(ch.resource_attrs) == {}
    assert json.loads(ch.span_events) == [{"attributes": {}}]
    extra = json.loads(ch.attributes_extra)
    assert extra["eval_attributes"] == expected
    assert extra[ORDINAL_KEY] == [1]
    assert "fi.skill.files_read.sha256" not in ch.attrs_string
    merged = merge_span_attributes(
        {"fi.skill.files_read.sha256": PATHS[0]},
        {UNMANAGED_COUNT_KEY: 2.0},
        {},
        {ORDINAL_KEY: [1], "eval_attributes": source},
    )
    assert merged == {**expected, "eval_attributes": expected}


def _inserted_rows(client, table):
    for call in client.insert.call_args_list:
        target, rows = call.args
        if target == table:
            for row in rows:
                yield dict(zip(call.kwargs["column_names"], row, strict=True))


@pytest.mark.slow
def test_backfill_scrubs_file_evidence_across_a_full_batch_and_dead_letters():
    from tracer.services.clickhouse.v2 import backfill

    batch_size = backfill._build_argparser().parse_args([]).batch_size
    assert batch_size == 50_000
    total = batch_size + 1
    hour = datetime(2026, 11, 1, 12, tzinfo=UTC)
    project_id = "44444444-4444-4444-8444-444444444444"
    # Missing trace IDs fail before attribute conversion, including the page tail.
    failures = {1, batch_size // 2, batch_size}
    private = {"fi.skill.files_read.path": PATHS[0], ORDINAL_KEY: "[1]"}
    evaluation = {"label": "useful"}
    resource = {"service.name": "worker"}
    event = {"name": "read", "attributes": {"size": 12}}
    nonspan = {**private, ORDINAL_KEY: [1]}
    fields = {
        "project_id": project_id,
        "start_time": hour,
        "eval_attributes": json.dumps({**evaluation, **private}),
        "resource_attributes": json.dumps({**resource, **nonspan}),
        "span_events": json.dumps(
            [{**event, "attributes": {**event["attributes"], **nonspan}}]
        ),
    }

    def span(i):
        return {
            **fields,
            "id": f"{i:016x}",
            "trace_id": None if i in failures else "02" * 16,
            "span_attributes": {"sequence": i, "normal": "kept", **private},
        }

    pg, http, bulk = MagicMock(), MagicMock(), MagicMock()
    cursor = pg.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = (
        [span(i) for i in range(1, batch_size + 1)],
        [span(total)],
    )
    result = backfill._process_window(
        pg,
        http,
        bulk,
        project_id=project_id,
        hour_bucket=hour,
        batch_size=batch_size,
        worker_id="worker",
        run_id="test",
        dry_run=False,
    )

    first, second = cursor.execute.call_args_list
    assert first.args[1]["batch_size"] == second.args[1]["batch_size"] == batch_size
    assert second.args[1]["last_id"] == f"{batch_size:016x}"
    sizes = [len(call.args[1]) for call in bulk.insert.call_args_list]
    assert sizes == [batch_size - len(failures), 1]
    dead = list(_inserted_rows(http, "spans_v2_dead_letter"))
    assert result["status"] == "completed"
    assert result["rows_inserted"] == sum(sizes)
    assert result["dead_letter_count"] == len(dead) == len(failures)
    assert sum(sizes) + len(dead) == result["rows_in_pg"] == total

    expected = (i for i in range(1, total + 1) if i not in failures)
    for i, row in zip(expected, _inserted_rows(bulk, "spans"), strict=True):
        assert row["id"] == f"{i:016x}"
        payload = str(row)
        assert "fi.skill.files_read" not in payload
        assert PATHS[0] not in payload
        assert row["attrs_string"] == {"normal": "kept"}
        assert row["attrs_number"] == {"sequence": i}
        assert row["attrs_bool"] == {}
        assert json.loads(row["attributes_extra"]) == {"eval_attributes": evaluation}
        assert json.loads(row["resource_attrs"]) == resource
        assert json.loads(row["span_events"]) == [event]

    assert {row["pg_id"] for row in dead} == {f"{i:016x}" for i in failures}
    for row in dead:
        assert row["error_class"] == "ADAPTER_FAIL"
        # Check the whole insert: error_message is separate from raw_pg_row.
        payload = str(row)
        assert "fi.skill.files_read" not in payload
        assert PATHS[0] not in payload
        raw = json.loads(row["raw_pg_row"])
        assert raw["id"] == row["pg_id"]
        sequence = int(row["pg_id"], 16)
        assert raw["span_attributes"] == {"sequence": sequence, "normal": "kept"}
        assert raw["eval_attributes"] == evaluation
        assert raw["resource_attributes"] == resource
        assert raw["span_events"] == [event]


@pytest.mark.parametrize("path", PATHS)
def test_only_contract_values_reach_storage(path):
    row, ch = _stored(
        {
            ORDINAL_KEY: [2, 0],
            UNMANAGED_COUNT_KEY: 1,
            "fi.skill.files_read.path": path,
        }
    )
    assert row["span_attributes"][ORDINAL_KEY] == [2, 0]
    assert json.loads(ch.attributes_extra)[ORDINAL_KEY] == [2, 0]
    assert ch.attrs_number[UNMANAGED_COUNT_KEY] == 1
    for attrs in (row["span_attributes"], row["eval_attributes"], ch.attrs_string):
        assert "fi.skill.files_read.path" not in attrs


ORG = "11111111-1111-4111-8111-111111111111"


def _convert_one(span, project):
    """The single-span converter, which looks the project up itself."""
    with (
        patch("tracer.utils.otel.get_or_create_project", return_value=project),
        patch("tracer.utils.otel.get_or_create_project_version", return_value=None),
    ):
        return convert_otel_span_to_observation_span(span, organization_id=ORG)


def _convert_batched(span, project):
    """The batch converter, given the projects its caller looked up."""
    return _convert_single_span(span, {("test", ORG, "observe"): project}, {}, ORG)


@pytest.mark.parametrize(
    "convert", [_convert_one, _convert_batched], ids=["single", "batch"]
)
def test_single_span_conversion_keeps_only_contract_values(convert):
    # A text-form batch is not evidence even though it decodes to a valid one,
    # and a JSON value that decodes into the namespace is checked again.
    attributes = {
        ORDINAL_KEY: "[1]",
        UNMANAGED_COUNT_KEY: 2,
        "fi.skill.files_read.path": PATHS[0],
        "fi.skill": json.dumps({"files_read": {"path": PATHS[0]}}),
    }
    private = {"fi.skill.files_read.path": PATHS[0], "normal": "kept"}
    span = {
        "span_id": "03" * 8,
        "trace_id": "04" * 16,
        "name": "skill.load",
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024600000000000,
        "status": "UNSET",
        "attributes": attributes,
        "resource": {"attributes": private},
        # No instrumentation scope: no profile filters these events first.
        "events": [{"name": "read", "attributes": private}],
    }
    project = SimpleNamespace(
        id="44444444-4444-4444-8444-444444444444", trace_type="observe"
    )
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        converted = convert(span, project)
    row = converted["observation_span"]
    assert row["resource_attributes"] == {"normal": "kept"}
    assert row["span_events"] == [{"name": "read", "attributes": {"normal": "kept"}}]
    for attrs in (row["span_attributes"], row["eval_attributes"]):
        assert attrs[UNMANAGED_COUNT_KEY] == 2
        assert ORDINAL_KEY not in attrs and "fi.skill" not in attrs
        assert PATHS[0] not in json.dumps(attrs, default=str)


def _span_with(attributes):
    return {
        "span_id": "05" * 8,
        "trace_id": "06" * 16,
        "name": "skill.load",
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024600000000000,
        "status": "UNSET",
        "attributes": attributes,
    }


@pytest.mark.parametrize(
    "convert", [_convert_one, _convert_batched], ids=["single", "batch"]
)
def test_text_eval_attributes_keep_no_file_evidence_when_stored(convert):
    # A text eval_attributes is decoded into an object before it is stored; the
    # evidence in it is taken out as at the top level. Text that is not JSON and
    # does not name the namespace is stored as sent.
    project = SimpleNamespace(
        id="44444444-4444-4444-8444-444444444444", trace_type="observe"
    )
    held = {ORDINAL_KEY: [1], "fi.skill.files_read.path": PATHS[0], "normal": "kept"}
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        decoded = convert(_span_with({"eval_attributes": json.dumps(held)}), project)
        plain = convert(_span_with({"eval_attributes": "a plain note"}), project)
    row = decoded["observation_span"]
    for attrs in (row["span_attributes"], row["eval_attributes"]):
        assert attrs["eval_attributes"] == {ORDINAL_KEY: [1], "normal": "kept"}
        assert PATHS[0] not in json.dumps(attrs, default=str)
    row = plain["observation_span"]
    for attrs in (row["span_attributes"], row["eval_attributes"]):
        assert attrs["eval_attributes"] == "a plain note"


def test_doubly_encoded_rows_are_read_like_the_call_link_resolver():
    # A row held as quoted JSON text (a String column read through
    # toJSONString) is decoded twice at every boundary, then scrubbed.
    old = {"fi.skill.files_read.sha256": PATHS[0], ORDINAL_KEY: [1], "kept": "value"}
    quoted = json.dumps(json.dumps(old))
    expected = {ORDINAL_KEY: [1], "kept": "value"}
    obj = SimpleNamespace(span_attributes=quoted, eval_attributes=quoted)
    assert ObservationSpanSerializer().get_span_attributes(obj) == expected
    assert nonspan_attributes(quoted) == {"kept": "value"}
    merged = merge_span_attributes({}, {}, {}, {"eval_attributes": quoted})
    assert merged == {"eval_attributes": expected}


@pytest.mark.parametrize(
    "check", [file_attributes_as_sent, nonspan_attributes_as_sent, events_as_sent]
)
@pytest.mark.parametrize(
    "value",
    [
        {"kept": "value", "eval_attributes": json.dumps({"kept": "value"})},
        json.dumps({"kept": "value"}),
        [{"name": "read", "attributes": json.dumps({"kept": "value"})}],
        json.dumps([{"name": "read", "attributes": {"kept": "value"}}]),
        "not json",
        '{"kept": "val',
        json.dumps(json.dumps(json.dumps({"kept": "value"}))),
        [1],
        7,
    ],
)
def test_bulk_checks_return_a_value_without_evidence_as_sent(check, value):
    assert check(value) is value


# Values that do not read as an attributes dict and name the namespace: text cut
# short (dotted and expanded keys), text quoted more times than the checks
# decode, and text or a value holding a list.
UNREAD_ATTRIBUTES = [
    '{"fi.skill.files_read.path": "' + PATHS[0],
    '{"fi": {"skill": {"files_read": {"path": "' + PATHS[0],
    json.dumps(json.dumps(json.dumps({"fi.skill.files_read.path": PATHS[0]}))),
    json.dumps([{"fi.skill.files_read.path": PATHS[0]}]),
    [{"fi.skill.files_read.path": PATHS[0]}],
]


@pytest.mark.parametrize("value", UNREAD_ATTRIBUTES)
def test_bulk_checks_store_unread_attributes_naming_the_namespace_empty(value):
    assert file_attributes_as_sent(value) == {}
    assert nonspan_attributes_as_sent(value) == {}
    legacy = {"kept": "value", "eval_attributes": value}
    assert file_attributes_as_sent(legacy) == {"kept": "value", "eval_attributes": {}}
    events = [{"name": "read", "attributes": value}]
    cleaned = [{"name": "read", "attributes": {}}]
    assert events_as_sent(events) == cleaned
    assert events_as_sent(json.dumps(events)) == json.dumps(cleaned)


@pytest.mark.parametrize(
    "value",
    [
        '[{"name": "read", "attributes": {"fi.skill.files_read.path": "' + PATHS[0],
        json.dumps(json.dumps([{"attributes": {"fi.skill.files_read.path": "x"}}])),
        json.dumps({"fi.skill.files_read.path": PATHS[0]}),
        {"fi.skill.files_read.path": PATHS[0]},
    ],
)
def test_bulk_checks_store_unread_events_naming_the_namespace_empty(value):
    assert events_as_sent(value) == []


def test_bulk_checks_write_text_naming_the_namespace_again():
    # A repeated key: the text holds both copies, its reading only the last.
    path = json.dumps({"files_read": {"path": PATHS[0]}})
    hidden = '{"fi": {"skill": ' + path + '}, "fi": 1}'
    assert file_attributes_as_sent(hidden) == '{"fi": 1}'
    assert nonspan_attributes_as_sent(hidden) == '{"fi": 1}'
    assert events_as_sent([{"attributes": hidden}]) == [{"attributes": '{"fi": 1}'}]
    attributes = json.dumps({"fi.skill.files_read.path": PATHS[0]})
    events = '[{"name": "read", "attributes": ' + attributes + ', "attributes": {}}]'
    assert events_as_sent(events) == '[{"name": "read", "attributes": {}}]'
    # Text that only mentions the namespace is kept as sent.
    quoted = json.dumps(json.dumps({"n": "files_read"}))
    for mention in ('{"note":"files_read"}', quoted):
        assert nonspan_attributes_as_sent(mention) is mention
        assert file_attributes_as_sent(mention) is mention
    # Text that repeats a key without any evidence keeps what it reads as.
    assert nonspan_attributes_as_sent('{"a": 1, "a": 2}') == '{"a": 2}'


# A key written with a JSON escape: the text never holds the literal mark.
ESCAPED_KEY = "files\\u005fread"
ESCAPED_NESTED = (
    '{"fi": {"skill": {"' + ESCAPED_KEY + '": {"path": "' + PATHS[0] + '"}}}'
)
ESCAPED_DOTTED = '{"fi.skill.' + ESCAPED_KEY + '.path": "' + PATHS[0] + '"}'


def test_bulk_checks_write_text_with_an_escaped_key_and_a_repeated_key_again():
    hidden = ESCAPED_NESTED + ', "fi": 1}'
    assert "files_read" not in hidden
    assert file_attributes_as_sent(hidden) == '{"fi": 1}'
    assert nonspan_attributes_as_sent(hidden) == '{"fi": 1}'
    assert events_as_sent([{"attributes": hidden}]) == [{"attributes": '{"fi": 1}'}]
    head = '[{"name": "read", "attributes": '
    events = head + ESCAPED_DOTTED + ', "attributes": {}}]'
    assert events_as_sent(events) == '[{"name": "read", "attributes": {}}]'
    nested = json.dumps([{"name": "read", "attributes": hidden}])
    cleaned = [{"name": "read", "attributes": '{"fi": 1}'}]
    assert events_as_sent(nested) == json.dumps(cleaned)
    legacy = {"eval_attributes": hidden}
    assert file_attributes_as_sent(legacy) == {"eval_attributes": '{"fi": 1}'}


def _encoded_again(segment):
    """*segment* as it is written one more layer of JSON text down."""
    return json.dumps(segment)[1:-1]


# The mark's first letter escaped by a layer whose own "u", or whose own
# backslash, is escaped by the layer above; then encoded up to twice more.
ESCAPED_ESCAPES = [
    segment
    for first in ("\\\\\\u00750066iles_read", "\\u005cu0066iles_read")
    for segment in (first, _encoded_again(first), _encoded_again(_encoded_again(first)))
]


def _dotted_with(segment):
    return '{"fi.skill.' + segment + '.path": "' + PATHS[0] + '"}'


# Text that does not read as its container and names the namespace with a
# JSON escape: cut short, or encoded more times than the checks decode.
ESCAPED_UNREAD = [
    ESCAPED_NESTED[:-3],
    ESCAPED_DOTTED[:-2],
    json.dumps(json.dumps(ESCAPED_DOTTED)),
    json.dumps(json.dumps(json.dumps(ESCAPED_DOTTED))),
    "[" + ESCAPED_DOTTED,
    *(_dotted_with(segment)[:-2] for segment in ESCAPED_ESCAPES),
    *(json.dumps(json.dumps(_dotted_with(segment))) for segment in ESCAPED_ESCAPES),
    # The mark split by a NUL character, written or escaped: COPY drops NUL
    # characters from jsonb keys.
    '{"fi.skill.files\x00_read.path": "' + PATHS[0],
    '{"fi.skill.files\\u0000_read.path": "' + PATHS[0],
]


@pytest.mark.parametrize("value", ESCAPED_UNREAD)
def test_bulk_checks_store_unread_text_with_an_escaped_key_empty(value):
    assert file_attributes_as_sent(value) == {}
    assert nonspan_attributes_as_sent(value) == {}
    assert file_attributes_as_sent({"eval_attributes": value}) == {
        "eval_attributes": {}
    }
    assert events_as_sent(value) == []
    events = [{"name": "read", "attributes": value}]
    assert events_as_sent(events) == [{"name": "read", "attributes": {}}]
    assert events_as_sent('[{"name": "read", "attributes": ' + value) == []


@pytest.mark.parametrize(
    "value",
    [
        '{"kept": "val\\u0041',
        '{"kept": "files\\u005fre',
        json.dumps(json.dumps('{"kept": "fi\\u005fle')),
        '{"kept": "C:\\\\dir\\\\file',
        '{"kept": "ends with a backslash\\',
    ],
)
def test_unread_text_without_the_mark_is_kept_whatever_its_escapes(value):
    assert nonspan_attributes_as_sent(value) is value
    assert file_attributes_as_sent(value) is value
    assert events_as_sent(value) is value


def test_a_long_backslash_run_is_checked_in_bounded_time():
    """Each pass over unread text is linear, and the passes are bounded: text
    still holding escapes after them, or too long to resolve, is stored empty."""
    run = "\\" * 200_000
    values = [
        '{"kept": "' + run + "x",
        '{"kept": "' + run + "u",
        '{"kept": "\\n' + "x" * (1 << 20),
    ]
    started = time.perf_counter()
    for value in values:
        assert nonspan_attributes_as_sent(value) == {}
        assert events_as_sent(value) == []
    assert time.perf_counter() - started < 10


def test_bulk_checks_keep_text_as_text_when_evidence_goes():
    sent = {"kept": "café", "fi.skill.files_read.path": PATHS[0], ORDINAL_KEY: [1]}
    kept = {"kept": "café"}
    allowed = {**kept, ORDINAL_KEY: [1]}
    text = json.dumps(kept, ensure_ascii=False)
    allowed_text = json.dumps(allowed, ensure_ascii=False)
    assert file_attributes_as_sent(json.dumps(sent)) == allowed_text
    assert file_attributes_as_sent(sent) == allowed
    legacy = {"eval_attributes": json.dumps(sent)}
    assert file_attributes_as_sent(legacy) == {"eval_attributes": allowed_text}
    assert nonspan_attributes_as_sent(json.dumps(sent)) == text
    assert nonspan_attributes_as_sent(json.dumps(json.dumps(sent))) == text
    other = {"name": "other", "attributes": json.dumps({"n": 1})}
    events = [{"name": "read", "attributes": json.dumps(sent)}, other]
    cleaned = [{"name": "read", "attributes": text}, other]
    assert events_as_sent(events) == cleaned
    assert events_as_sent(events)[1] is other
    encoded = json.dumps(cleaned, ensure_ascii=False)
    assert events_as_sent(json.dumps(events)) == encoded


@pytest.mark.django_db
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("form", METADATA_LINK_FORMS)
def test_a_quoted_text_call_link_in_eval_attributes_outlives_the_sanitizer(
    organization, workspace, form, level
):
    # eval_attributes held as quoted JSON text (a String column read through
    # toJSONString): the file evidence goes, the call link stays, and the
    # recording gate still withholds the run's recordings.
    call = linked_call(organization, workspace, level)
    link = _metadata_link(form, call.id)
    stored = {**link, "fi.skill.files_read.sha256": PATHS[0], ORDINAL_KEY: [1]}
    quoted = json.dumps(json.dumps(stored))

    attributes = merge_span_attributes(
        {"eval_attributes": quoted, "recording_url": RECORDING_URL}, {}, {}, {}
    )

    assert attributes["eval_attributes"] == {**link, ORDINAL_KEY: [1]}
    assert PATHS[0] not in json.dumps(attributes)
    links, _ = span_call_links(attributes)
    assert str(call.id) in links
    gate = PageRecordingGate(organization, [attributes])
    assert gate.withholds(attributes)


# Historical rows still held under the old evidence names, as the remaining
# read paths find them. A span attribute map keeps the bounded ordinal; a
# metadata, resource or event map keeps no key of the namespace at all.
OLD_EVIDENCE = {
    "fi.skill.files_read.sha256": PATHS[0],
    ORDINAL_KEY: [1],
    "kept": "value",
}
KEPT_ATTRIBUTES = {ORDINAL_KEY: [1], "kept": "value"}
KEPT_NONSPAN = {"kept": "value"}
# The same map held as quoted JSON text (a String column read through
# toJSONString), as the call-link resolver reads it.
QUOTED = json.dumps(json.dumps(OLD_EVIDENCE))
QUOTED_EVENTS = json.dumps([{"name": "read", "attributes": QUOTED}])
KEPT_EVENTS = [{"name": "read", "attributes": KEPT_NONSPAN}]


def _evidence_span():
    """A ClickHouse span row with the old evidence in every column a read path
    returns: the typed map, the overflow, ``eval_attributes`` as quoted text,
    the metadata, the resource attributes and the events."""
    return replace(
        ch_span(
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            {"fi.skill.files_read.sha256": PATHS[0], "kept": "value"},
            QUOTED,
            extra=json.dumps(
                {
                    "eval_attributes": QUOTED,
                    ORDINAL_KEY: [1],
                    "fi.skill.files_read.name": PATHS[0],
                }
            ),
        ),
        span_events=QUOTED_EVENTS,
        resource_attrs=QUOTED,
    )


def test_dataset_cells_from_spans_do_not_carry_file_evidence():
    from tracer.tasks.dataset import _export_span_field_value

    ch = _evidence_span()
    row = {
        "attributes_extra": ch.attributes_extra,
        "attrs_string": ch.attrs_string,
        "metadata": ch.metadata,
        "resource_attrs": ch.resource_attrs,
        "span_events": ch.span_events,
    }
    expected = {
        "eval_attributes": KEPT_ATTRIBUTES,
        "span_attributes": KEPT_ATTRIBUTES,
        "metadata": KEPT_NONSPAN,
        "span_events": KEPT_EVENTS,
    }
    # A CHSpan is read by ``_chspan_field_value``, a dict row by its own branch.
    for source in (ch, row):
        for field, kept in expected.items():
            assert _export_span_field_value(source, field) == kept, (source, field)
    assert _export_span_field_value(row, "resource_attributes") == KEPT_NONSPAN


def test_dataset_cells_named_after_a_raw_column_do_not_carry_file_evidence():
    # A mapping may name any column its read returns, not only the allow-listed
    # field names: the typed maps, the overflow JSON and the resource JSON hold
    # the same evidence as ``span_attributes`` does.
    from tracer.tasks.dataset import _export_span_field_value

    ch = replace(
        _evidence_span(),
        attrs_number={"fi.skill.files_read.size": 12.0, "kept": 1.0},
        attrs_bool={"fi.skill.files_read.flag": 1, "kept": 1},
    )
    row = {
        field: getattr(ch, field)
        for field in (
            "attributes_extra",
            "attrs_string",
            "attrs_number",
            "attrs_bool",
            "resource_attrs",
        )
    }
    expected = {
        "attributes_extra": {"eval_attributes": KEPT_ATTRIBUTES, ORDINAL_KEY: [1]},
        "attrs_string": {"kept": "value"},
        "attrs_number": {"kept": 1.0},
        "attrs_bool": {"kept": 1},
        "resource_attrs": KEPT_NONSPAN,
    }
    for source in (ch, row):
        for field, kept in expected.items():
            value = _export_span_field_value(source, field)
            assert value == kept, (source, field)
            assert PATHS[0] not in json.dumps(value)


def test_django_dict_and_playground_view_do_not_carry_file_evidence():
    from model_hub.views.separate_evals import _chspan_to_eval_playground_view
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    span = _evidence_span()

    assert CHSpanReader.to_django_dict(span)["metadata"] == KEPT_NONSPAN
    view = _chspan_to_eval_playground_view(span)
    assert view.metadata == KEPT_NONSPAN
    assert view.resource_attributes == KEPT_NONSPAN


def test_trace_detail_metadata_does_not_carry_file_evidence():
    from tracer.services.clickhouse.v2.query_builders.trace_detail import (
        retrieve_trace_detail_ch,
    )
    from tracer.tests.test_ch25_trace_detail_v2 import (
        _FakeAnalytics,
        _patch_v2_pg,
        _root_span_row,
    )

    analytics = _FakeAnalytics(
        project_rows=[{"project_id": "P1"}],
        span_rows=[_root_span_row(metadata_json=QUOTED)],
    )
    with ExitStack() as stack:
        _patch_v2_pg(stack, project_accessible=True, pg_trace=None)
        result = retrieve_trace_detail_ch(MagicMock(), MagicMock(), "T1", analytics)

    span = result["observation_spans"][0]["observation_span"]
    assert span["metadata"] == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(result, default=str)


def test_span_detail_metadata_does_not_carry_file_evidence():
    from tracer.models.project import Project
    from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
    from tracer.tests.test_ch25_trace_detail_v2 import _root_span_row
    from tracer.views.observation_span import ObservationSpanView

    detail = TraceDetailRead(
        project_id="P1",
        spans=(_root_span_row(project_id="P1", metadata_json=QUOTED),),
        eval_config_ids=(),
        evals=(),
        annotations=(),
        query_count=3,
        elapsed_ms=0.0,
    )
    project_manager = MagicMock()
    project_manager.filter.return_value.values_list.return_value.__getitem__.return_value = [
        "P1"
    ]
    request = SimpleNamespace(
        organization=SimpleNamespace(id="ORG1"),
        workspace=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="ORG1")),
    )

    with (
        patch.object(Project, "no_workspace_objects", project_manager),
        patch("tracer.views.observation_span.V2AnalyticsQueryService"),
        patch(
            "tracer.services.clickhouse.v2.trace_detail_reads.read_span_detail",
            return_value=detail,
        ),
    ):
        response = unwrap(ObservationSpanView.retrieve)(
            ObservationSpanView(), request, pk="S1"
        )

    assert response.status_code == 200
    span = response.data["result"]["observation_span"]
    assert span["metadata"] == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(span, default=str)


def test_annotation_source_dict_does_not_carry_file_evidence():
    source = chspan_to_annotation_source_dict(_evidence_span())

    assert source["metadata"] == KEPT_NONSPAN
    assert source["events"] == KEPT_EVENTS
    assert source["resource_attributes"] == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(source, default=str)


def test_eval_loader_span_does_not_carry_file_evidence():
    from tracer.services.clickhouse.v2.eval_loader import _construct_from_chspan

    span = _construct_from_chspan(_evidence_span())

    assert span.metadata == KEPT_NONSPAN
    assert span.span_events == KEPT_EVENTS
    assert span.resource_attributes == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(span.span_attributes)


def test_voice_call_detail_does_not_carry_file_evidence(monkeypatch):
    root = {
        **voice_span(ROOT, kind="conversation"),
        "span_attributes": json.dumps(
            {
                "fi.skill.files_read.sha256": PATHS[0],
                ORDINAL_KEY: [1],
                "eval_attributes": QUOTED,
            }
        ),
        "attrs_string": {"fi.skill.files_read.name": PATHS[0], "kept": "value"},
        "metadata_json": QUOTED,
    }
    child = {
        **voice_span(CHILD, ROOT),
        "span_attributes": json.dumps(OLD_EVIDENCE),
        "metadata_json": QUOTED,
    }

    response = render_call(monkeypatch, [root, child], expected=None)

    assert response.status_code == 200
    result = response.data["result"]
    root_out, child_out = result["observation_span"]
    assert root_out["span_attributes"] == {
        **KEPT_ATTRIBUTES,
        "eval_attributes": KEPT_ATTRIBUTES,
    }
    assert root_out["metadata"] == KEPT_NONSPAN
    assert result["call_metadata"] == KEPT_NONSPAN
    assert child_out["span_attributes"] == KEPT_ATTRIBUTES
    assert child_out["metadata"] == KEPT_NONSPAN
    assert PATHS[0] not in json.dumps(result, default=str)


@pytest.mark.django_db
def test_read_trace_span_tool_does_not_return_file_evidence(project, monkeypatch):
    from ai_tools.base import ToolContext
    from ai_tools.registry import registry
    from tracer.models.trace import Trace

    span = _evidence_span()
    reader = MagicMock()
    reader.list_by_trace.return_value = [span]
    manager = MagicMock()
    manager.__enter__.return_value = reader
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: manager)
    monkeypatch.setattr(
        Trace.objects,
        "get",
        Mock(return_value=SimpleNamespace(project_id=project.id)),
    )
    context = ToolContext(
        project.workspace.created_by, project.organization, project.workspace
    )

    result = registry.get("read_trace_span").run(
        {"trace_id": str(uuid.uuid4()), "span_id": span.id}, context
    )

    assert not result.is_error, result.content
    assert "### Metadata" in result.content and "### Events" in result.content
    assert "kept" in result.content
    assert "fi.skill.files_read" not in result.content
    assert PATHS[0] not in result.content


def test_replay_session_span_dict_does_not_carry_file_evidence():
    from tracer.utils.replay_session import _chspan_to_legacy_dict

    legacy = _chspan_to_legacy_dict(_evidence_span())

    assert legacy["span_attributes"] == KEPT_ATTRIBUTES
    assert legacy["eval_attributes"] == KEPT_ATTRIBUTES
    assert PATHS[0] not in json.dumps(legacy, default=str)


# The ``fi`` and ``fi.skill`` containers hold the namespace in the forms the
# stores hand back: expanded dicts, dotted keys inside a container, and JSON
# text (single or doubly quoted), whole or cut short.
LOAD = {"load": {"root_file": True}}
SKILL_TEXT = json.dumps({"files_read": {"name": PATHS[0]}, **LOAD})
FI_TEXT = json.dumps({"skill": {"files_read": {"name": PATHS[0]}, **LOAD}, "x": 1})
# Text that repeats a key: the first copy holds the evidence, and the last
# value, which is what the text reads as, hides it.
HIDDEN_FI_TEXT = (
    '{"skill": {"files_read": {"name": '
    + json.dumps(PATHS[0])
    + '}}, "skill": '
    + json.dumps(LOAD)
    + "}"
)
NESTED_FORMS = {
    "nested-dict": (
        {"fi": {"skill": {"files_read": {"name": PATHS[0]}, **LOAD}, "x": 1}},
        {"fi": {"skill": LOAD, "x": 1}},
    ),
    "dotted-in-container": (
        {"fi": {"skill.files_read.name": PATHS[0], "x": 1}},
        {"fi": {"x": 1}},
    ),
    "skill-container": (
        {"fi.skill": {"files_read": {"name": PATHS[0]}, **LOAD}},
        {"fi.skill": LOAD},
    ),
    "only-evidence": ({"fi": {"skill": {"files_read": {"name": PATHS[0]}}}}, {}),
    # Array-valued evidence, flat and inside a container.
    "flat-arrays": (
        {"fi.skill.files_read": PATHS, "fi.skill.files_read.name": [PATHS[0]]},
        {},
    ),
    "array-in-container": (
        {"fi": {"skill": {"files_read": PATHS, **LOAD}}},
        {"fi": {"skill": LOAD}},
    ),
    "single-encoded-text": ({"fi": FI_TEXT}, {"fi": {"skill": LOAD, "x": 1}}),
    "skill-text": ({"fi.skill": SKILL_TEXT}, {"fi.skill": LOAD}),
    "doubly-quoted-text": (
        {"fi": json.dumps(FI_TEXT)},
        {"fi": {"skill": LOAD, "x": 1}},
    ),
    # Text that repeats a key is written again from what it reads as.
    "text-repeating-a-key": (
        {"fi": HIDDEN_FI_TEXT},
        {"fi": json.dumps({"skill": LOAD})},
    ),
    "quoted-text-repeating-a-key": (
        {"fi": json.dumps(HIDDEN_FI_TEXT)},
        {"fi": json.dumps({"skill": LOAD})},
    ),
    # Text that does not decode to an object cannot be shown free of evidence.
    "array-text": ({"fi": json.dumps([{"skill": {"files_read": PATHS[0]}}])}, {}),
    "cut-text": ({"fi": FI_TEXT[:40]}, {}),
    "triply-quoted-text": ({"fi": json.dumps(json.dumps(FI_TEXT))}, {}),
    "scalar-text": ({"fi.skill": json.dumps(PATHS[0])}, {}),
    # A list held directly at a container key: its objects are the container's
    # value; any other item cannot be shown free of evidence.
    "list-under-fi": (
        {"fi": [{"skill": {"files_read": {"name": PATHS[0]}, **LOAD}}]},
        {"fi": [{"skill": LOAD}]},
    ),
    "list-under-skill": (
        {"fi.skill": [{"files_read": {"name": PATHS[0]}}, LOAD]},
        {"fi.skill": [{}, LOAD]},
    ),
    "list-with-text-item": (
        {"fi": [{"x": 1}, json.dumps({"skill": {"files_read": PATHS[0]}})]},
        {},
    ),
}


@pytest.mark.parametrize("form", NESTED_FORMS)
def test_evidence_is_removed_from_every_container_form(form):
    held, expected = NESTED_FORMS[form]
    attributes = {**held, "kept": "value"}
    kept = {**expected, "kept": "value"}

    assert nonspan_attributes(attributes) == kept
    assert stored_file_attributes(attributes) == kept
    assert sanitize_skill_files_read(attributes) == kept
    assert stored_events([{"name": "read", "attributes": attributes}]) == [
        {"name": "read", "attributes": kept}
    ]
    assert PATHS[0] not in json.dumps(
        stored_file_attributes(json.dumps(attributes)), default=str
    )


def test_a_container_text_without_evidence_is_left_as_stored():
    held = {"fi": json.dumps({"skill": LOAD}), "fi.skill": json.dumps(LOAD)}

    assert nonspan_attributes(held) == held
    assert sanitize_skill_files_read(held) is held


def test_bounded_counts_survive_a_container_form_alongside_evidence():
    held = {
        "fi": FI_TEXT,
        ORDINAL_KEY: [1],
        UNMANAGED_COUNT_KEY: 2,
        DROPPED_COUNT_KEY: -1,
    }

    assert stored_file_attributes(held) == {
        "fi": {"skill": LOAD, "x": 1},
        ORDINAL_KEY: [1],
        UNMANAGED_COUNT_KEY: 2,
    }


def test_reserved_keys_names_only_the_evidence_namespace():
    keys = [
        "fi.skill.files_read",
        "fi.skill.files_read.name",
        ORDINAL_KEY,
        "fi.skill.files_reader",
        "fi.skill.load.root_file",
        "fi.skill",
        "fi",
        "kept",
        None,
        7,
    ]

    assert reserved_keys(keys) == (
        "fi.skill.files_read",
        "fi.skill.files_read.name",
        ORDINAL_KEY,
    )
    assert reserved_keys(iter(["kept"])) == ()
    assert "cannot be requested" in RESERVED_KEY_MESSAGE


def test_reserved_value_key_adds_the_containers_that_hold_the_evidence():
    from tracer.utils.skill_files_read import reserved_value_key

    for key in ("fi", "fi.skill", "fi.skill.files_read", "fi.skill.files_read.name"):
        assert reserved_value_key(key)
    # Matched as stored: COPY drops NUL characters from jsonb keys.
    for key in ("f\x00i", "fi.sk\x00ill", "fi.skill.files\x00_read.name"):
        assert reserved_value_key(key)
    for key in ("fi.skill.load", "fi.skill.files_reader", "fi.x", "kept", "", None, 7):
        assert not reserved_value_key(key)
    # Listing key names is unchanged: the containers are not evidence names.
    assert reserved_keys(["fi", "fi.skill"]) == ()


# Flat keys that hold the namespace after other segments, as a legacy or
# foreign row can store them in a flat map.
MID_KEY_NAMES = [
    "x.fi.skill.files_read.path",
    "x.fi.skill.files_read",
    "app.v1.fi.skill.files_read.ordinal",
    "x.fi.skill.files\x00_read.path",
]
# Near misses: the namespace does not stand as whole segments in these.
MID_KEY_NEAR_MISSES = [
    "x.fi.skill.files_reader",
    "fi.x.skill.files_read",
    "xfi.skill.files_read.path",
    "x.fi.skills.files_read.name",
    "x.fi.skill.files_read_count",
]


def test_a_key_holding_the_namespace_after_other_segments_is_reserved():
    from tracer.utils.filter_operators import validate_json_map_filter_value
    from tracer.utils.skill_files_read import reserved_value_key

    for key in MID_KEY_NAMES:
        assert reserved(key), key
        assert reserved_value_key(key), key
    for key in MID_KEY_NEAR_MISSES:
        assert not reserved(key), key
        assert not reserved_value_key(key), key
    # A map filter member is refused by the same check. A NUL character is
    # refused there earlier, as a control character.
    for key in MID_KEY_NAMES:
        if "\x00" in key:
            continue
        with pytest.raises(ValueError) as refused:
            validate_json_map_filter_value({key: PATHS[0], "n": 1})
        assert str(refused.value) == RESERVED_KEY_MESSAGE, key
    allowed = {**dict.fromkeys(MID_KEY_NEAR_MISSES, "x"), "n": 1}
    assert validate_json_map_filter_value(allowed) == allowed
    # Read back, and written, the reserved keys go and the near misses stay.
    held = {
        **dict.fromkeys(MID_KEY_NAMES, PATHS[0]),
        **dict.fromkeys(MID_KEY_NEAR_MISSES, "kept"),
    }
    kept = dict.fromkeys(MID_KEY_NEAR_MISSES, "kept")
    assert reserved_keys(held) == tuple(sorted(MID_KEY_NAMES))
    assert nonspan_attributes(held) == kept
    assert stored_file_attributes(held) == kept
    assert sanitize_skill_files_read(held) == kept


# A file-read key nested, under its own full name, below another key: its
# flattened path ("fi.skill.fi.skill.files_read.path") falls outside the
# namespace prefix, yet the key names the namespace.
NESTED_NAME = "fi.skill.files_read.path"
# Nested keys that only hold the letters, in other namespaces: always kept.
OTHER_NESTED = {"other.files_read.path": "kept", "fi.skill.files_reader": "kept"}
NESTED_SKILL_TEXT = json.dumps({NESTED_NAME: PATHS[0], **LOAD})
# JSON text holding a file-read key, as the Go collector keeps a span attribute
# under an ordinary key ({"x": "{\"fi.skill.files_read.path\":\"P\"}"}).
EVIDENCE_TEXT = json.dumps({NESTED_NAME: PATHS[0]}, separators=(",", ":"))
OWN_NAME_FORMS = {
    "below-the-skill-container": (
        {"fi.skill": {NESTED_NAME: PATHS[0], **LOAD}},
        {"fi.skill": LOAD},
    ),
    "only-evidence": ({"fi.skill": {NESTED_NAME: PATHS[0]}}, {}),
    "below-the-expanded-skill-container": (
        {"fi": {"skill": {NESTED_NAME: PATHS[0]}, "x": 1}},
        {"fi": {"x": 1}},
    ),
    "below-a-skill-container-named-again": (
        {"fi.skill": {"fi.skill": {"files_read": {"path": PATHS[0]}}, **LOAD}},
        {"fi.skill": LOAD},
    ),
    "below-an-ordinary-key": (
        {"app": {NESTED_NAME: PATHS[0], **OTHER_NESTED}},
        {"app": OTHER_NESTED},
    ),
    "namespace-key-below-an-ordinary-key": (
        {"app": {"fi.skill.files_read": [PATHS[0]], **OTHER_NESTED}},
        {"app": OTHER_NESTED},
    ),
    "nul-split-name-below-an-ordinary-key": (
        {"app": {"fi.skill.files\x00_read.path": PATHS[0], "n": 1}},
        {"app": {"n": 1}},
    ),
    "container-below-an-ordinary-key": (
        {"app": {"fi": {"skill": {"files_read": {"path": PATHS[0]}}}, "n": 1}},
        {"app": {"n": 1}},
    ),
    "array-item": (
        {"items": [{NESTED_NAME: PATHS[0], **OTHER_NESTED}, "kept"]},
        {"items": [OTHER_NESTED, "kept"]},
    ),
    # An ordinary map stays, as {}, when the evidence was all it held.
    "deep-array-item": (
        {"a": {"b": [[{"c": {NESTED_NAME: PATHS[0]}}]]}},
        {"a": {"b": [[{"c": {}}]]}},
    ),
    "skill-text": ({"fi.skill": NESTED_SKILL_TEXT}, {"fi.skill": LOAD}),
    "doubly-quoted-skill-text": (
        {"fi.skill": json.dumps(NESTED_SKILL_TEXT)},
        {"fi.skill": LOAD},
    ),
    "skill-text-below-an-ordinary-key": (
        {"app": {"fi.skill": NESTED_SKILL_TEXT}},
        {"app": {"fi.skill": LOAD}},
    ),
    # Text under an ordinary key that names the namespace is read as container
    # text is, and served as text again with the evidence taken out.
    "text-below-an-ordinary-key": ({"x": EVIDENCE_TEXT}, {"x": "{}"}),
    "doubly-quoted-text-below-an-ordinary-key": (
        {"x": json.dumps(EVIDENCE_TEXT)},
        {"x": "{}"},
    ),
    "escaped-text-below-an-ordinary-key": ({"x": ESCAPED_DOTTED}, {"x": "{}"}),
    "text-beside-other-keys": (
        {"x": json.dumps({NESTED_NAME: PATHS[0], **OTHER_NESTED})},
        {"x": json.dumps(OTHER_NESTED)},
    ),
    "text-holding-a-container": (
        {"x": json.dumps({"fi": {"skill": {"files_read": PATHS}}, "n": 1})},
        {"x": json.dumps({"n": 1})},
    ),
    "text-holding-a-list": (
        {"x": json.dumps([{NESTED_NAME: PATHS[0], "n": 1}, "kept"])},
        {"x": json.dumps([{"n": 1}, "kept"])},
    ),
    "text-inside-text": (
        {"x": json.dumps({"y": EVIDENCE_TEXT, "n": 1})},
        {"x": json.dumps({"y": "{}", "n": 1})},
    ),
    "text-in-a-list-item": (
        {"items": [EVIDENCE_TEXT, "kept"]},
        {"items": ["{}", "kept"]},
    ),
    "text-in-a-nested-map": (
        {"app": {"x": EVIDENCE_TEXT, "n": 1}},
        {"app": {"x": "{}", "n": 1}},
    ),
    # Text that names the namespace but does not read as a map or a list
    # cannot be shown free of evidence: a map drops its key, and a list keeps
    # the item's place as "".
    "cut-text-below-an-ordinary-key": ({"x": EVIDENCE_TEXT[:-2]}, {}),
    "cut-text-in-a-list-item": (
        {"items": [EVIDENCE_TEXT[:-2], "kept"]},
        {"items": ["", "kept"]},
    ),
}


@pytest.mark.parametrize("form", OWN_NAME_FORMS)
def test_a_nested_key_named_in_the_namespace_is_removed_at_any_depth(form):
    held, expected = OWN_NAME_FORMS[form]
    attributes = {**held, "kept": "value"}
    kept = {**expected, "kept": "value"}
    quoted = json.dumps(json.dumps(attributes))

    assert nonspan_attributes(attributes) == kept
    assert nonspan_attributes(quoted) == kept
    assert stored_file_attributes(attributes) == kept
    assert stored_file_attributes(quoted) == kept
    assert stored_events([{"name": "read", "attributes": attributes}]) == [
        {"name": "read", "attributes": kept}
    ]
    assert stored_events(json.dumps([{"name": "read", "attributes": quoted}])) == [
        {"name": "read", "attributes": kept}
    ]
    # One value read by its key, as the user and trace lists read it.
    for key, value in held.items():
        served = stored_file_attributes({key: value})
        assert served == ({key: expected[key]} if key in expected else {}), key
    # Bounded top-level counts survive beside it, and eval_attributes is
    # cleaned the same way, held as a map or as quoted text.
    counts = {ORDINAL_KEY: [1], UNMANAGED_COUNT_KEY: 2}
    assert stored_file_attributes({**attributes, **counts}) == {**kept, **counts}
    for legacy in (attributes, quoted):
        assert stored_file_attributes({"eval_attributes": legacy}) == {
            "eval_attributes": kept
        }
    extra = {**attributes, "eval_attributes": quoted}
    merged = merge_span_attributes({}, {}, {}, extra)
    assert merged == {**kept, "eval_attributes": kept}
    assert PATHS[0] not in json.dumps(merged)


def test_nested_counts_go_with_the_evidence_and_top_level_counts_stay():
    held = {
        "app": {ORDINAL_KEY: [1], UNMANAGED_COUNT_KEY: 2, "n": 1},
        "fi.skill": {DROPPED_COUNT_KEY: 0, **LOAD},
        ORDINAL_KEY: [3],
        DROPPED_COUNT_KEY: 4,
    }

    assert stored_file_attributes(held) == {
        "app": {"n": 1},
        "fi.skill": LOAD,
        ORDINAL_KEY: [3],
        DROPPED_COUNT_KEY: 4,
    }
    assert nonspan_attributes(held) == {"app": {"n": 1}, "fi.skill": LOAD}


def test_ordinary_nested_keys_holding_the_letters_are_served_as_stored():
    held = {
        "app": {
            **OTHER_NESTED,
            "files_read": {"path": "kept"},
            "skill": {"files_read": "kept"},
        },
        "items": [{"files_read.count": 2, "fi.skill.load": {"files_read": 1}}],
        # Below a container, an ordinary map is read on its own: its path,
        # fi.x.skill.files_read, is not in the namespace.
        "fi": {"x": {"skill": {"files_read": "kept"}}},
        "fi.skill": {"load": {"files_read": "kept"}},
        "kept": "value",
    }

    assert nonspan_attributes(held) is held
    assert stored_file_attributes(held) is held
    event = {"name": "read", "meta": OTHER_NESTED, "attributes": held}
    assert stored_events([event]) == [event]
    for key, value in held.items():
        assert stored_file_attributes({key: value}) == {key: value}, key


def test_an_event_key_named_in_the_namespace_is_removed_at_any_depth():
    events = [
        {
            "name": "read",
            NESTED_NAME: PATHS[0],
            "meta": {"fi.skill": {NESTED_NAME: PATHS[0]}, "n": 1},
            "attributes": {"app": {NESTED_NAME: PATHS[0]}, "kept": "value"},
        },
        {"name": "note", "meta": OTHER_NESTED},
        [{NESTED_NAME: PATHS[0], "n": 1}],
        "text",
    ]
    expected = [
        {"name": "read", "meta": {"n": 1}, "attributes": {"app": {}, **KEPT_NONSPAN}},
        {"name": "note", "meta": OTHER_NESTED},
        [{"n": 1}],
        "text",
    ]

    assert stored_events(events) == expected
    assert stored_events(json.dumps(events)) == expected
    assert stored_events(events)[1] is events[1]


def test_text_below_an_ordinary_key_is_checked_in_every_span_column():
    # The Go collector keeps the span attribute as text in the typed string
    # map; the same text in the metadata, resource and event columns.
    held = {"x": EVIDENCE_TEXT, "kept": "value"}
    served = {"x": "{}", "kept": "value"}
    span = replace(
        ch_span(str(uuid.uuid4()), str(uuid.uuid4()), held, json.dumps(held)),
        span_events=json.dumps([{"name": "read", "attributes": held}]),
        resource_attrs=json.dumps(held),
    )

    source = chspan_to_annotation_source_dict(span)

    assert source["span_attributes"] == served
    assert source["metadata"] == served
    assert source["resource_attributes"] == served
    assert source["events"] == [{"name": "read", "attributes": served}]
    assert PATHS[0] not in json.dumps(source, default=str)
    assert merge_span_attributes(held, {}, {}, {}) == served
    obj = SimpleNamespace(span_attributes=held, eval_attributes=None)
    assert ObservationSpanSerializer().get_span_attributes(obj) == served
    # An event's own keys, and an event held as text, are checked as well.
    events = [{"name": "read", "x": EVIDENCE_TEXT}, EVIDENCE_TEXT, "text"]
    assert stored_events(events) == [{"name": "read", "x": "{}"}, "{}", "text"]


def test_text_below_an_ordinary_key_that_repeats_a_key_is_written_again():
    # The first copy holds the evidence; the text reads as the last one.
    hidden = '{"a": ' + EVIDENCE_TEXT + ', "a": 1}'
    again = json.dumps({"a": 1})
    held = {"x": hidden, "items": [hidden], "kept": "value"}
    served = {"x": again, "items": [again], "kept": "value"}

    assert nonspan_attributes(held) == served
    assert stored_file_attributes(held) == served
    assert stored_events([hidden]) == [again]


# Text that names the namespace, looks like JSON and does not read as a map or
# a list within the two decodings container text gets: cut short (the mark
# written, then escaped), quoted more times than that, and the JSON text of a
# string.
UNREAD_TEXT = [
    EVIDENCE_TEXT[:-2],
    ESCAPED_DOTTED[:-2],
    json.dumps(json.dumps(EVIDENCE_TEXT)),
    json.dumps(NESTED_NAME + "=" + PATHS[0]),
    "\x00" + EVIDENCE_TEXT[:-2],
    # A list cut short after a scalar.
    "[1, " + EVIDENCE_TEXT[:-2],
    "[NaN, " + EVIDENCE_TEXT[:-2],
]


@pytest.mark.parametrize(
    "text",
    [
        "a note on files_read",
        "files_read = []\nfor path in files_read: pass",
        "[INFO] files_read: 3 files",
        "[2026-12-13 05:16:00] files_read: 3 files",
        "[note] files_read",
        "[nullable] files_read",
        "[0x1f] files_read",
    ],
)
def test_prose_or_code_that_mentions_the_name_is_served_as_stored(text):
    """Only text that looks like JSON can hold evidence as structure."""
    held = {"x": text, "items": [text, "kept"], "kept": "value"}

    assert nonspan_attributes(held) is held
    assert stored_file_attributes(held) is held
    assert merge_span_attributes(held, {}, {}, {}) == held
    assert stored_events([text]) == [text]


@pytest.mark.parametrize("text", UNREAD_TEXT)
def test_unread_text_naming_the_namespace_is_not_served(text):
    """It cannot be shown free of evidence: a map drops its key, as it drops
    container text that does not decode, and a list keeps the item's place."""
    held = {"x": text, "items": [text, "kept"], "kept": "value"}
    served = {"items": ["", "kept"], "kept": "value"}

    assert nonspan_attributes(held) == served
    assert stored_file_attributes(held) == served
    assert merge_span_attributes(held, {}, {}, {}) == served
    event = {"name": "read", "x": text, "attributes": held}
    assert stored_events([event, text]) == [
        {"name": "read", "attributes": served},
        "",
    ]


@pytest.mark.parametrize(
    "text,looks",
    [
        ('{"a": 1', True),
        ('"quoted', True),
        ("[[", True),
        ('[ "a', True),
        ("[0, {", True),
        ("[true,", True),
        ("[NaN, {", True),
        ("[1]", True),
        ("[ -1.5e-3 , 2", True),
        ("[-Infinity]", True),
        ("\x00 [\x00\n{", True),
        ("[2026-12-13 05:16:00] files_read", False),
        ("[INFO] files_read", False),
        ("[note] files_read", False),
        ("[nullable] files_read", False),
        ("[0x1f] files_read", False),
        ("[1.] files_read", False),
        ("[] files_read", False),
        ("plain files_read", False),
        ("", False),
    ],
)
def test_text_looks_like_json_by_one_rule(text, looks):
    """After NUL characters and leading whitespace: an object, a quoted string,
    or a list opening with an object, a list, a quoted string, or a scalar
    followed by "," or "]". The collector must read text by the same rule."""
    from tracer.utils.skill_files_read import _looks_like_json

    assert _looks_like_json(text) is looks


def test_ordinary_text_with_nothing_to_take_out_is_served_as_stored():
    """Text that does not name the namespace is never decoded. JSON text that
    names it with nothing to take out is decoded, and kept as the same text."""
    from tracer.utils import skill_files_read

    mention = json.dumps(OTHER_NESTED)
    held = {
        "json": json.dumps({"n": 1, "items": [1, 2]}),
        "prose": 'plain prose, a backslash \\ and a quote "',
        "mention": mention,
        "items": [json.dumps({"n": 1}), "plain prose", mention],
        "app": {"text": json.dumps([{"n": 1}])},
        "kept": "value",
    }
    event = {"name": "note", "meta": held}

    assert nonspan_attributes(held) is held
    assert stored_file_attributes(held) is held
    assert merge_span_attributes(held, {}, {}, {}) == held
    decode = skill_files_read._decoded_flagged
    with patch.object(skill_files_read, "_decoded_flagged", wraps=decode) as decoded:
        [served] = stored_events([event])
    assert served is event
    assert [call.args[0] for call in decoded.call_args_list] == [mention, mention]
    text = held["json"]
    assert stored_events([text, "plain prose"])[0] is text


def test_a_value_nested_past_the_walk_depth_is_kept_or_emptied():
    """Past the walk depth a value is kept as it is when its text does not
    name the namespace, and emptied when it does, so a read never runs into
    the recursion limit (600 levels here hold 1,200 maps and lists)."""
    from tracer.utils.skill_files_read import _MAX_WALK_DEPTH

    def nest(leaf, depth):
        for _ in range(depth):
            leaf = {"n": [leaf]}
        return leaf

    kept = {"a": nest({"kept": "value"}, _MAX_WALK_DEPTH)}
    assert nonspan_attributes(kept) is kept
    for depth in (_MAX_WALK_DEPTH, 600):
        served = nonspan_attributes({"a": nest({NESTED_NAME: PATHS[0]}, depth)})
        assert set(served) == {"a"}
        assert "files_read" not in json.dumps(served)


def test_a_map_filter_member_named_in_the_namespace_is_refused():
    from tracer.utils.filter_operators import validate_json_map_filter_value

    for member in ("fi", "fi.skill", "fi.skill.files_read", NESTED_NAME):
        with pytest.raises(ValueError) as refused:
            validate_json_map_filter_value({member: PATHS[0], "n": 1})
        assert str(refused.value) == RESERVED_KEY_MESSAGE
    allowed = {**OTHER_NESTED, "files_read": "x", "n": 1}
    assert validate_json_map_filter_value(allowed) == allowed


# Every column the dataset export can read from a span. The ones that hold an
# attribute map are cleaned by ``_export_span_field_value``; the rest hold no
# attribute map. A new column must be placed in one set or the other.
CLEANED_EXPORT_COLUMNS = {
    "metadata",
    "span_events",
    "resource_attrs",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
    "attributes_extra",
}
NON_EVIDENCE_EXPORT_COLUMNS = {
    "project_id",
    "trace_id",
    "parent_span_id",
    "name",
    "observation_type",
    "operation_name",
    "start_time",
    "end_time",
    "latency_ms",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "status",
    "status_message",
    "tags",
    "input",
    "output",
    "eval_status",
    "semconv_source",
    "input_item_hashes",
    "output_item_hashes",
    "tool_def_hashes",
    "item_scope_id",
    "payload_encoding",
    "payload_envelope",
    "trace_session_id",
    "created_at",
    "saved_tags_project",
}


def test_every_dataset_export_column_is_cleaned_or_holds_no_evidence():
    from tracer.services.clickhouse.v2.span_reader import _EXPORT_COLUMN_SQL
    from tracer.tasks.dataset import _STORED_ATTRIBUTE_COLUMNS, _export_span_field_value

    assert CLEANED_EXPORT_COLUMNS.isdisjoint(NON_EVIDENCE_EXPORT_COLUMNS)
    assert set(_EXPORT_COLUMN_SQL) == (
        CLEANED_EXPORT_COLUMNS | NON_EVIDENCE_EXPORT_COLUMNS
    )
    assert _STORED_ATTRIBUTE_COLUMNS <= CLEANED_EXPORT_COLUMNS

    held = {
        "metadata": QUOTED,
        "span_events": QUOTED_EVENTS,
        "resource_attrs": QUOTED,
        "attrs_string": {"fi.skill.files_read.name": PATHS[0], "kept": "value"},
        "attrs_number": {"fi.skill.files_read.size": 12.0, "kept": 1.0},
        "attrs_bool": {"fi.skill.files_read.flag": 1, "kept": 1},
        "attributes_extra": json.dumps(
            {"fi": FI_TEXT, "fi.skill.files_read.name": PATHS[0], "kept": "value"}
        ),
    }
    assert set(held) == CLEANED_EXPORT_COLUMNS
    for column, value in held.items():
        cleaned = json.dumps(_export_span_field_value({column: value}, column))
        assert "files_read" not in cleaned, column
        assert PATHS[0] not in cleaned, column

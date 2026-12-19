"""File evidence keeps bounded integers, never names or emitter strings."""

import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_URL,
)
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.services.clickhouse.v2.adapter import adapt
from tracer.services.clickhouse.v2.span_reader import merge_span_attributes
from tracer.services.simulation_recordings import PageRecordingGate, span_call_links
from tracer.tests.test_simulation_call_recordings import (
    METADATA_LINK_FORMS,
    _metadata_link,
    linked_call,
)
from tracer.utils.otel import (
    _convert_single_span,
    convert_otel_span_to_observation_span,
)
from tracer.utils.otlp_file_evidence import sanitize_otlp_json
from tracer.utils.skill_files_read import (
    DROPPED_COUNT_KEY,
    ORDINAL_KEY,
    UNMANAGED_COUNT_KEY,
    events_as_sent,
    file_attributes_as_sent,
    nonspan_attributes,
    nonspan_attributes_as_sent,
    reserved,
    sanitize_skill_files_read,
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

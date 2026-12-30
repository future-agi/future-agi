"""Scale and boundary coverage for nested skill file-read attributes."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, span_row
from tracer.tests.test_skill_files_read_sanitizer import PATHS
from tracer.utils.otel import _convert_single_span
from tracer.utils.skill_files_read import (
    _MAX_ESCAPED_LENGTH,
    _MAX_UNESCAPES,
    DROPPED_COUNT_KEY,
    MAX_COUNT,
    MAX_ENTRIES,
    ORDINAL_KEY,
    UNMANAGED_COUNT_KEY,
    _text_names_namespace,
    events_as_sent,
    file_attributes_as_sent,
    nonspan_attributes,
    nonspan_attributes_as_sent,
    sanitize_skill_files_read,
    stored_attribute_value,
    stored_file_attributes,
)
from tracer.utils.trace_ingestion import _parse_otel_request

PRIVATE_PATH = PATHS[0]
FIXTURE_PATH = (
    Path(__file__).parents[3]
    / "fi-collector"
    / "pkg"
    / "adapter"
    / "testdata"
    / "file_read_scale.json"
)
# Shared with the collector's Split tests (file_read_holders_test.go).
NESTED_NAMES_PATH = FIXTURE_PATH.with_name("file_read_nested_names.json")


def _scale_fixture():
    return json.loads(FIXTURE_PATH.read_text())


def _nested_holder_attributes(entries=MAX_ENTRIES, holders=MAX_ENTRIES):
    evidence = {"path": PRIVATE_PATH, "name": PRIVATE_PATH}
    fi_items = [
        {"files_read": evidence, "kept": f"array-item-{index}"}
        for index in range(holders)
    ]
    skill_items = [
        {"files_read": evidence, "kept": f"skill-item-{index}"}
        for index in range(holders)
    ]
    eval_items = [
        {"files_read": evidence, "kept": f"eval-array-item-{index}"}
        for index in range(holders)
    ]
    return {
        "fi": {"skill": fi_items},
        "fi.skill": skill_items,
        "eval_attributes": {
            "fi": {"skill": eval_items},
            ORDINAL_KEY: list(range(entries)),
            UNMANAGED_COUNT_KEY: MAX_COUNT,
            DROPPED_COUNT_KEY: MAX_COUNT,
        },
        ORDINAL_KEY: list(range(entries)),
        UNMANAGED_COUNT_KEY: MAX_COUNT,
        DROPPED_COUNT_KEY: MAX_COUNT,
        "kept": "top-level",
    }


def _wire_value(value):
    if isinstance(value, dict):
        return {
            "kvlistValue": {
                "values": [
                    {"key": key, "value": _wire_value(item)}
                    for key, item in value.items()
                ]
            }
        }
    if isinstance(value, list):
        return {"arrayValue": {"values": [_wire_value(item) for item in value]}}
    if isinstance(value, int):
        return {"intValue": str(value)}
    return {"stringValue": value}


def _wire_attributes(attributes):
    return [
        {"key": key, "value": _wire_value(value)} for key, value in attributes.items()
    ]


def _parsed_wire_attributes(attributes):
    request = {
        "resource_spans": [
            {"scope_spans": [{"spans": [{"attributes": _wire_attributes(attributes)}]}]}
        ]
    }
    return _parse_otel_request(request)[0]["attributes"]


def _assert_clean(value):
    encoded = json.dumps(value, default=str)
    assert PRIVATE_PATH not in encoded
    assert '"files_read"' not in encoded


def _stored(attributes):
    """The converted span and its ``spans`` row for ``attributes`` as sent."""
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
        converted = _convert_single_span(
            span, {("test", org, "observe"): project}, {}, org
        )
    row = converted["observation_span"]
    fields = {**dict.fromkeys(SPAN_FIELDS), **row, "project_id": project.id}
    return row, span_row(fields, ingested_at_ns=1)


def test_nested_maps_in_arrays_in_maps_are_removed_from_all_storage_forms():
    attributes = _nested_holder_attributes()
    row, stored_row = _stored(attributes)

    for stored in (row["span_attributes"], row["eval_attributes"]):
        _assert_clean(stored)
        assert stored[ORDINAL_KEY] == list(range(MAX_ENTRIES))
        assert stored[UNMANAGED_COUNT_KEY] == MAX_COUNT
        assert stored[DROPPED_COUNT_KEY] == MAX_COUNT

    _assert_clean(row["resource_attributes"])
    _assert_clean(stored_row)
    overflow = json.loads(stored_row["attributes_extra"])
    assert overflow[ORDINAL_KEY] == list(range(MAX_ENTRIES))
    # Integer attributes are stored in the number map as floats.
    assert stored_row["attrs_number"][UNMANAGED_COUNT_KEY] == float(MAX_COUNT)
    assert stored_row["attrs_number"][DROPPED_COUNT_KEY] == float(MAX_COUNT)


def test_trace_ingestion_converts_the_same_nested_shapes_without_file_text():
    attributes = _nested_holder_attributes()
    converted = _parsed_wire_attributes(attributes)
    stored = file_attributes_as_sent(converted)

    _assert_clean(stored)
    assert stored[ORDINAL_KEY] == list(range(MAX_ENTRIES))
    assert stored[UNMANAGED_COUNT_KEY] == MAX_COUNT
    assert stored[DROPPED_COUNT_KEY] == MAX_COUNT
    assert stored["kept"] == "top-level"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (ORDINAL_KEY, list(range(MAX_ENTRIES))),
        (UNMANAGED_COUNT_KEY, MAX_COUNT),
        (DROPPED_COUNT_KEY, MAX_COUNT),
    ],
)
def test_python_boundaries_match_the_collector_contract(key, value):
    attributes = {key: value}
    assert sanitize_skill_files_read(attributes) == attributes
    assert file_attributes_as_sent(attributes) == attributes


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (ORDINAL_KEY, list(range(MAX_ENTRIES + 1))),
        (UNMANAGED_COUNT_KEY, MAX_COUNT + 1),
        (DROPPED_COUNT_KEY, MAX_COUNT + 1),
    ],
)
def test_one_past_each_count_boundary_is_dropped(key, value):
    attributes = {
        key: value,
        "kept": "value",
        "fi.skill.files_read.path": PRIVATE_PATH,
    }
    result = sanitize_skill_files_read(attributes)
    assert result == {"kept": "value"}
    _assert_clean(result)


def _encoded_again(value):
    return json.dumps(value)[1:-1]


def _namespace_at_escape_depth(depth):
    value = "files\\u005fread"
    for _ in range(depth - 1):
        value = _encoded_again(value)
    return '{"kept":' + value


def _no_mark_at_escape_depth(depth):
    # The base's one escape takes one pass; each encoding adds one more.
    value = '{"kept":"\\X'
    for _ in range(depth - 1):
        value = _encoded_again(value)
    return value


def test_container_text_layers_keep_the_limit_and_drop_one_past():
    base = {"skill": {"files_read": {"path": PRIVATE_PATH}}, "kept": "yes"}
    at_limit = json.dumps(json.dumps(base))
    one_past = json.dumps(json.dumps(json.dumps(base)))

    # Cleaned container text is stored as the object it reads as.
    assert file_attributes_as_sent({"fi": at_limit}) == {"fi": {"kept": "yes"}}
    # One layer past the limit is not read, so the whole holder is dropped.
    assert file_attributes_as_sent({"fi": one_past}) == {}


def test_escape_depth_and_escaped_value_size_are_bounded():
    at_depth = _namespace_at_escape_depth(_MAX_UNESCAPES)
    one_past_depth = _namespace_at_escape_depth(_MAX_UNESCAPES + 1)
    for value in (at_depth, one_past_depth):
        assert _text_names_namespace(value)
        assert file_attributes_as_sent(value) == {}

    # Without the mark: text that resolves in exactly the allowed passes is not
    # read as the namespace; one more layer leaves an escape and is.
    assert not _text_names_namespace(_no_mark_at_escape_depth(_MAX_UNESCAPES))
    assert _text_names_namespace(_no_mark_at_escape_depth(_MAX_UNESCAPES + 1))

    prefix = '{"kept":"'
    suffix = r'\n"}'
    at_size = (
        prefix + ("x" * (_MAX_ESCAPED_LENGTH - len(prefix) - len(suffix))) + suffix
    )
    one_past_size = (
        prefix + ("x" * (_MAX_ESCAPED_LENGTH - len(prefix) - len(suffix) + 1)) + suffix
    )
    assert not _text_names_namespace(at_size)
    assert _text_names_namespace(one_past_size)
    assert file_attributes_as_sent(at_size) == at_size
    assert file_attributes_as_sent(one_past_size) == one_past_size

    unread_prefix = '{"kept":"'
    at_unread = (
        unread_prefix + ("x" * (_MAX_ESCAPED_LENGTH - len(unread_prefix) - 1)) + "\\"
    )
    one_past_unread = (
        unread_prefix + ("x" * (_MAX_ESCAPED_LENGTH - len(unread_prefix))) + "\\"
    )
    assert not _text_names_namespace(at_unread)
    assert _text_names_namespace(one_past_unread)
    assert file_attributes_as_sent(at_unread) == at_unread
    assert file_attributes_as_sent(one_past_unread) == {}


def test_nested_eval_attributes_keep_exact_boundary_counts_and_drop_one_past():
    at_limit = _nested_holder_attributes(MAX_ENTRIES)
    one_past = _nested_holder_attributes(MAX_ENTRIES + 1)

    for attributes in (at_limit, one_past):
        cleaned = file_attributes_as_sent(attributes)
        _assert_clean(cleaned)
        assert cleaned["eval_attributes"][UNMANAGED_COUNT_KEY] == MAX_COUNT
        assert cleaned["eval_attributes"][DROPPED_COUNT_KEY] == MAX_COUNT

    assert ORDINAL_KEY in file_attributes_as_sent(at_limit)["eval_attributes"]
    assert ORDINAL_KEY not in file_attributes_as_sent(one_past)["eval_attributes"]


def _assert_fixture_projection(cleaned, expected):
    expected_ordinals = expected["ordinal"]
    if expected_ordinals is None:
        assert ORDINAL_KEY not in cleaned
    else:
        assert cleaned[ORDINAL_KEY] == expected_ordinals
    for key, expected_value in (
        (UNMANAGED_COUNT_KEY, expected["unmanaged_count"]),
        (DROPPED_COUNT_KEY, expected["dropped_count"]),
    ):
        if expected_value is None:
            assert key not in cleaned
        else:
            assert cleaned[key] == expected_value


# The fixture names the bounded values by their last segment.
_FIXTURE_KEYS = {
    "ordinal": ORDINAL_KEY,
    "unmanaged_count": UNMANAGED_COUNT_KEY,
    "dropped_count": DROPPED_COUNT_KEY,
}


def _fixture_eval(expected):
    """The stored eval_attributes map a fixture case expects: full key names,
    with the values it gives as null left out."""
    return {
        _FIXTURE_KEYS.get(key, key): value
        for key, value in expected.items()
        if value is not None
    }


def test_shared_scale_fixture_covers_python_and_otlp_parity():
    fixture = _scale_fixture()
    assert fixture["limits"] == {
        "max_entries": MAX_ENTRIES,
        "max_ordinal": 999999,
        "max_count": MAX_COUNT,
        "max_unescapes": _MAX_UNESCAPES,
        "max_escaped_length": _MAX_ESCAPED_LENGTH,
        "container_text_layers": 2,
        "holder_items_at_limit": MAX_ENTRIES,
    }

    for case in fixture["cases"]:
        attributes = {
            **case["attributes"],
            "eval_attributes": case["eval_attributes"],
        }
        cleaned = file_attributes_as_sent(attributes)
        wire_attributes = {
            **attributes,
            "eval_attributes": json.dumps(attributes["eval_attributes"]),
        }
        converted = file_attributes_as_sent(_parsed_wire_attributes(wire_attributes))
        expected_eval = _fixture_eval(case["eval"])
        for stored in (cleaned, converted):
            _assert_clean(stored)
            _assert_fixture_projection(stored, case["span"])
            stored_eval = stored["eval_attributes"]
            if isinstance(stored_eval, str):
                # Sent as JSON text, the nested map is stored as text.
                stored_eval = json.loads(stored_eval)
            assert stored_eval == expected_eval


def test_shared_fixture_holder_list_count_is_bounded_without_truncation():
    fixture = _scale_fixture()
    at_limit = _nested_holder_attributes(
        entries=fixture["limits"]["max_entries"],
        holders=fixture["limits"]["holder_items_at_limit"],
    )
    over_limit = _nested_holder_attributes(
        entries=fixture["limits"]["max_entries"],
        holders=fixture["limits"]["holder_items_at_limit"] + 1,
    )

    for attributes, expected_holders in (
        (at_limit, fixture["limits"]["holder_items_at_limit"]),
        (over_limit, fixture["limits"]["holder_items_at_limit"] + 1),
    ):
        values = (
            file_attributes_as_sent(attributes),
            file_attributes_as_sent(_parsed_wire_attributes(attributes)),
        )
        for cleaned in values:
            _assert_clean(cleaned)
            assert len(cleaned["eval_attributes"]["fi"]["skill"]) == expected_holders
            assert len(cleaned["fi"]["skill"]) == expected_holders
            assert cleaned[ORDINAL_KEY] == list(range(MAX_ENTRIES))


# Keys whose own name is in the namespace, or is a container key, nested under
# an outer key whose path does not lead into the namespace: fi.skill holding
# fi.skill.files_read.path is evidence as the same key is at the top.


def _nested_name_cases():
    """The shared cases, with each ``long_text`` value built and added to both
    the attributes and the expected attributes."""
    cases = json.loads(NESTED_NAMES_PATH.read_text())["cases"]
    for case in cases:
        for key, spec in case.pop("long_text", {}).items():
            text = spec["head"] + spec["unit"] * spec["times"] + spec["tail"]
            assert len(text) > _MAX_ESCAPED_LENGTH and "\\" in text, key
            case["attributes"][key] = text
            case["expected"][key] = text
    return cases


def _objects_from_text(values):
    """Each top-level text value that holds a JSON object, read as that object:
    the collector stores a cleaned container as text where Python stores the
    object it reads as."""
    result = {}
    for key, value in values.items():
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except ValueError:
                decoded = None
            if isinstance(decoded, dict):
                value = decoded
        result[key] = value
    return result


def test_shared_nested_name_cases_match_the_collector():
    # The collector's Split tests read the same cases
    # (TestSplitMatchesTheSharedNestedNameCases).
    cases = _nested_name_cases()
    assert cases
    for case in cases:
        expected = _objects_from_text(case["expected"])
        attributes = case["attributes"]
        direct = file_attributes_as_sent(attributes)
        converted = file_attributes_as_sent(_parsed_wire_attributes(attributes))
        for stored in (direct, converted):
            assert PRIVATE_PATH not in json.dumps(stored), case["name"]
            assert _objects_from_text(stored) == expected, case["name"]


def test_the_exact_shape_alone_leaves_nothing_of_the_evidence():
    attributes = {
        "fi.skill": {"fi.skill.files_read.path": PRIVATE_PATH},
        "kept": "yes",
    }
    assert file_attributes_as_sent(attributes) == {"kept": "yes"}
    assert sanitize_skill_files_read(attributes) == {"kept": "yes"}
    # OTLP conversion drops the nested key as it converts the container, which
    # may then stay as an empty map; nothing of the evidence does.
    converted = file_attributes_as_sent(_parsed_wire_attributes(attributes))
    _assert_clean(converted)
    assert converted["kept"] == "yes"


def test_the_shape_one_level_deeper_and_split_by_a_nul_character():
    attributes = {
        "fi.skill": {
            "fi.skill": {"fi.skill.files_read.path": PRIVATE_PATH, "load": "a"},
            "meta": {"fi.skill.files\x00_read.path": PRIVATE_PATH, "note": "b"},
        },
    }
    assert file_attributes_as_sent(attributes) == {
        "fi.skill": {"fi.skill": {"load": "a"}, "meta": {"note": "b"}}
    }


def test_a_container_list_item_is_cleaned_item_by_item():
    # The collector drops such a list whole; neither keeps the evidence.
    attributes = {
        "fi.skill": [{"fi.skill.files_read.path": PRIVATE_PATH, "load": "kept"}],
    }
    assert file_attributes_as_sent(attributes) == {"fi.skill": [{"load": "kept"}]}


def test_nested_bounded_values_in_eval_attributes_keep_only_top_level_ones():
    attributes = {
        "eval_attributes": {
            ORDINAL_KEY: [1],
            "custom.meta": {ORDINAL_KEY: [2], UNMANAGED_COUNT_KEY: 3, "note": "kept"},
            "fi.skill": {DROPPED_COUNT_KEY: 4, "load": "kept"},
        },
        ORDINAL_KEY: [5],
    }
    assert file_attributes_as_sent(attributes) == {
        "eval_attributes": {
            ORDINAL_KEY: [1],
            "custom.meta": {"note": "kept"},
            "fi.skill": {"load": "kept"},
        },
        ORDINAL_KEY: [5],
    }


def test_container_text_under_an_ordinary_key_is_read_and_cleaned():
    text = json.dumps({"fi.skill.files_read.path": PRIVATE_PATH, "load": "kept"})
    # Stored as the object the text reads as; the collector keeps it as text.
    assert file_attributes_as_sent({"custom.meta": {"fi.skill": text}}) == {
        "custom.meta": {"fi.skill": {"load": "kept"}}
    }


def test_nested_names_are_removed_from_resource_and_event_attributes():
    held = {
        "fi.skill": {"fi.skill.files_read.path": PRIVATE_PATH, "load": "kept"},
        "custom.items": [{"fi.skill.files_read.path": PRIVATE_PATH, "name": "kept"}],
        "kept": "yes",
    }
    expected = {
        "fi.skill": {"load": "kept"},
        "custom.items": [{"name": "kept"}],
        "kept": "yes",
    }
    assert nonspan_attributes_as_sent(held) == expected
    assert events_as_sent([{"name": "read", "attributes": held}]) == [
        {"name": "read", "attributes": expected}
    ]


def test_the_exact_shape_reaches_no_stored_form():
    row, stored_row = _stored(
        {
            "fi.skill": {"fi.skill.files_read.path": PRIVATE_PATH, "load": "kept"},
            "eval_attributes": {
                "fi.skill": {"fi.skill.files_read.path": PRIVATE_PATH},
                "kept": "eval",
            },
            "kept": "top-level",
        }
    )
    _assert_clean(row["span_attributes"])
    _assert_clean(row["eval_attributes"])
    _assert_clean(stored_row)


def test_ordinary_keys_outside_the_namespace_are_kept_as_sent():
    attributes = {
        "other.files_read.path": "kept-1",
        "custom.meta": {
            "files_read": {"path": "kept-2"},
            "other.files_read.path": "kept-3",
            "fi.skill.files_reader": "kept-4",
        },
        "custom.items": [{"files_read": "kept-5"}],
        "fi.skill": {"load.files_read_count": "kept-6"},
    }
    assert file_attributes_as_sent(attributes) is attributes
    assert nonspan_attributes_as_sent(attributes) is attributes
    assert file_attributes_as_sent(_parsed_wire_attributes(attributes)) == attributes


def test_eval_attributes_in_resource_and_event_attributes_are_cleaned():
    # Resource and event attributes have no second pass for eval_attributes, so
    # the map is cleaned where it stands, as the collector cleans it.
    held = {
        "eval_attributes": {
            "fi.skill": {"fi.skill.files_read.path": PRIVATE_PATH},
            "fi": {"skill": {"files_read": {"path": PRIVATE_PATH}}},
            "kept": "x",
        }
    }
    expected = {"eval_attributes": {"kept": "x"}}
    assert nonspan_attributes_as_sent(held) == expected
    assert nonspan_attributes(held) == expected
    assert events_as_sent([{"name": "read", "attributes": held}]) == [
        {"name": "read", "attributes": expected}
    ]


def test_container_names_holding_scalars_are_kept_at_any_depth():
    attributes = {
        "fi": 1,
        "custom.meta": {"fi": 2, "fi.skill": True, "items": [{"fi": None}]},
    }
    assert sanitize_skill_files_read(attributes) is attributes
    assert nonspan_attributes_as_sent(attributes) is attributes


def test_json_text_under_an_ordinary_key_is_checked_by_every_writer():
    # As the collector checks it (ordinaryText): text that names the namespace
    # is cleaned when it reads as an object or a list, dropped when it only
    # looks like JSON and names the containers, and kept as sent when it is
    # prose. In a list a cleaned item stays in its place as text, and a dropped
    # one becomes None.
    evidence = json.dumps({"fi.skill.files_read.path": PRIVATE_PATH, "load": "kept"})
    cut = evidence[:-2]
    prose = "files_read = []"
    held = {
        "x": json.dumps({"fi.skill.files_read.path": PRIVATE_PATH}),
        "custom.note": evidence,
        "custom.quoted": json.dumps(evidence),
        "custom.cut": cut,
        "custom.quoted_note": json.dumps("see fi.skill.files_read"),
        "custom.items": [evidence, cut, prose],
        "custom.prose": prose,
        "kept": "yes",
    }
    cleaned = json.dumps({"load": "kept"})
    expected = {
        "custom.note": cleaned,
        "custom.quoted": cleaned,
        "custom.items": [cleaned, None, prose],
        "custom.prose": prose,
        "kept": "yes",
    }
    assert sanitize_skill_files_read(held) == expected
    assert file_attributes_as_sent(held) == expected
    assert nonspan_attributes_as_sent(held) == expected
    assert events_as_sent([{"name": "read", "attributes": held}]) == [
        {"name": "read", "attributes": expected}
    ]

    mentions = {
        "custom.prose": prose,
        "custom.items": [prose, {"note": "List the keys under fi.skill.files_read."}],
    }
    assert sanitize_skill_files_read(mentions) is mentions
    assert file_attributes_as_sent(mentions) is mentions
    assert nonspan_attributes_as_sent(mentions) is mentions

    # The text reads as its last copy of "a", which holds nothing of the
    # namespace; it is written again, so the earlier copy is not kept.
    hidden = '{"a": {"fi.skill.files_read.path": "' + PRIVATE_PATH + '"}, "a": "kept"}'
    assert nonspan_attributes_as_sent({"custom.note": hidden}) == {
        "custom.note": '{"a": "kept"}'
    }


@pytest.mark.parametrize(
    "text",
    [
        str({"files_read": ["a.py"], "query": "x"}),
        '{"query": "x", "files_read": ["a.py", "b.p',
        json.dumps("how many files_read so far?"),
        '{"skill": "pdf", "files_read": ["a.p',
        '{"file": "config.fig", "skills": 2, "files_read": ["a.p',
        '{"files_read": ["C:\\',
        '{"files_read": "line\\nskill \\u0061',
    ],
)
def test_unread_text_with_a_files_read_key_of_its_own_is_stored_as_sent(text):
    # As the collector keeps it (TestSplitKeepsUnreadTextWithAFilesReadKeyOfItsOwn):
    # the key sits under no container, so the text is the sender's own input.
    held = {"input.value": text, "custom.items": [text]}
    for write in (
        sanitize_skill_files_read,
        file_attributes_as_sent,
        nonspan_attributes_as_sent,
    ):
        assert write(held) == held
        # Under a key path that leads into the containers it is dropped.
        for below in ({"x.fi.skill": text}, {"x.fi": {"skill": text}}):
            assert write({**below, "kept": "yes"}) == {"kept": "yes"}


@pytest.mark.parametrize(
    "text",
    [
        '{"fi": {"n": 1, "skill": {"files_read": {"path": "' + PRIVATE_PATH,
        str({"fi": {"skill": {"files_read": PRIVATE_PATH}}}),
        '"\\nfi: {\\nskill: {files_read: ' + PRIVATE_PATH,
        '{"\\u0066i": {"skill": {"files_read": {"path": "' + PRIVATE_PATH,
        '{"fi": {"skill": {"files_read": "' + PRIVATE_PATH + "\\",
    ],
)
def test_unread_text_that_names_the_containers_is_never_stored(text):
    held = {"input.value": text, "custom.items": [text], "kept": "yes"}
    expected = {"custom.items": [None], "kept": "yes"}
    for write in (
        sanitize_skill_files_read,
        file_attributes_as_sent,
        nonspan_attributes_as_sent,
    ):
        assert write(held) == expected


def test_lists_opening_with_any_value_and_separators_are_checked_by_the_writers():
    evidence = json.dumps({"fi.skill.files_read.path": PRIVATE_PATH, "load": "kept"})
    held = {
        "custom.separators": "\x1c" + evidence + "\x1f",
        "custom.number_first": "[0, " + evidence + "]",
        "custom.nan_first": "[NaN, " + evidence + "]",
        "custom.cut_number_first": "[0, " + evidence[:-2],
        "custom.log": "[INFO] files_read: 3 files",
        "custom.timestamp_log": "[2026-12-13 05:16:00] files_read: 3 files",
        "custom.label": "[note] files_read is listed",
        "kept": "yes",
    }

    for write in (sanitize_skill_files_read, nonspan_attributes_as_sent):
        stored = write(held)
        assert PRIVATE_PATH not in json.dumps(stored)
        assert json.loads(stored["custom.separators"]) == {"load": "kept"}
        assert json.loads(stored["custom.number_first"]) == [0, {"load": "kept"}]
        assert "custom.cut_number_first" not in stored
        assert stored["custom.log"] == held["custom.log"]
        assert stored["custom.timestamp_log"] == held["custom.timestamp_log"]
        assert stored["custom.label"] == held["custom.label"]
        assert stored["kept"] == "yes"


def test_long_escaped_text_under_an_ordinary_key_is_dropped_only_with_the_mark():
    # As the collector checks it (TestSplitReadsLongEscapedTextAsNamingTheNamespace):
    # text too long to resolve is read as JSON, and when it does not decode it
    # is kept as sent unless it shows the mark.
    long = "x" * _MAX_ESCAPED_LENGTH
    held = {
        "custom.prose": "note " + long + "\\n",
        "custom.cut": '{"kept":"' + long + "\\n",
        "custom.repr": "[{'role': 'user', 'content': '" + long + "\\n'}]",
        "custom.marked": '{"fi.skill.files_read.path":"' + long + "\\n",
        "kept": "yes",
    }
    expected = {key: value for key, value in held.items() if key != "custom.marked"}
    for write in (sanitize_skill_files_read, nonspan_attributes_as_sent):
        assert write(held) == expected
    # Under a container key such text is still dropped.
    assert file_attributes_as_sent({"fi": held["custom.cut"], "kept": "yes"}) == {
        "kept": "yes"
    }


def test_container_keys_below_the_top_level_keep_text_and_lists_without_the_mark():
    # As the collector keeps them (holderText and holderValue).
    attributes = {
        "labels": {"en": "Hello", "fi": "Hei"},
        "custom.meta": {"labels": {"fi": ["Hei", "Moi"], "fi.skill": "plain"}},
    }
    assert sanitize_skill_files_read(attributes) is attributes
    assert nonspan_attributes_as_sent(attributes) is attributes
    assert file_attributes_as_sent(attributes) is attributes
    assert nonspan_attributes(attributes) is attributes
    assert stored_file_attributes(attributes) is attributes
    assert (
        stored_attribute_value(attributes["labels"], key="labels")
        is attributes["labels"]
    )
    assert stored_attribute_value({"fi": ["Hei", "Moi"]}, key="tags") == {
        "fi": ["Hei", "Moi"]
    }

    marked = {"labels": {"fi": "see files_read", "fi.skill": ["files_read"]}}
    assert sanitize_skill_files_read(marked) == {}
    assert nonspan_attributes(marked) == {"labels": {}}
    assert stored_file_attributes(marked) == {"labels": {}}
    # Top-level container keys holding non-JSON text are still dropped.
    assert nonspan_attributes({"fi": "Hei", "kept": "yes"}) == {"kept": "yes"}
    assert stored_file_attributes({"fi": "Hei", "kept": "yes"}) == {"kept": "yes"}

"""Scale and boundary coverage for nested skill file-read attributes."""

import json
from pathlib import Path

import pytest

from tracer.tests.test_skill_files_read_sanitizer import PATHS, _stored
from tracer.utils.skill_files_read import (
    _MAX_ESCAPED_LENGTH,
    _MAX_UNESCAPES,
    DROPPED_COUNT_KEY,
    MAX_COUNT,
    MAX_ENTRIES,
    ORDINAL_KEY,
    UNMANAGED_COUNT_KEY,
    _text_names_namespace,
    file_attributes_as_sent,
    sanitize_skill_files_read,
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
        {"key": key, "value": _wire_value(value)}
        for key, value in attributes.items()
    ]


def _parsed_wire_attributes(attributes):
    request = {
        "resource_spans": [
            {
                "scope_spans": [
                    {"spans": [{"attributes": _wire_attributes(attributes)}]}
                ]
            }
        ]
    }
    return _parse_otel_request(request)[0]["attributes"]


def _assert_clean(value):
    encoded = json.dumps(value, default=str)
    assert PRIVATE_PATH not in encoded
    assert '"files_read"' not in encoded


def test_nested_maps_in_arrays_in_maps_are_removed_from_all_storage_forms():
    attributes = _nested_holder_attributes()
    row, ch = _stored(attributes)

    for stored in (row["span_attributes"], row["eval_attributes"]):
        _assert_clean(stored)
        assert stored[ORDINAL_KEY] == list(range(MAX_ENTRIES))
        assert stored[UNMANAGED_COUNT_KEY] == MAX_COUNT
        assert stored[DROPPED_COUNT_KEY] == MAX_COUNT

    _assert_clean(row["resource_attributes"])
    _assert_clean(ch.attributes_extra)
    assert json.loads(ch.attributes_extra)[ORDINAL_KEY] == list(range(MAX_ENTRIES))
    # Integer attributes are stored in the number map as floats.
    assert ch.attrs_number[UNMANAGED_COUNT_KEY] == float(MAX_COUNT)
    assert ch.attrs_number[DROPPED_COUNT_KEY] == float(MAX_COUNT)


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
        prefix
        + ("x" * (_MAX_ESCAPED_LENGTH - len(prefix) - len(suffix)))
        + suffix
    )
    one_past_size = (
        prefix
        + ("x" * (_MAX_ESCAPED_LENGTH - len(prefix) - len(suffix) + 1))
        + suffix
    )
    assert not _text_names_namespace(at_size)
    assert _text_names_namespace(one_past_size)
    assert file_attributes_as_sent(at_size) == at_size
    assert file_attributes_as_sent(one_past_size) == one_past_size

    unread_prefix = '{"kept":"'
    at_unread = unread_prefix + (
        "x" * (_MAX_ESCAPED_LENGTH - len(unread_prefix) - 1)
    ) + "\\"
    one_past_unread = unread_prefix + (
        "x" * (_MAX_ESCAPED_LENGTH - len(unread_prefix))
    ) + "\\"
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
            assert (
                len(cleaned["eval_attributes"]["fi"]["skill"])
                == expected_holders
            )
            assert len(cleaned["fi"]["skill"]) == expected_holders
            assert cleaned[ORDINAL_KEY] == list(range(MAX_ENTRIES))

"""Attribute value readers serve a stored value the way every other read path
does: text stored under an ordinary key with skill file-read evidence in it is
served cleaned, or not at all, before any count, cursor or search reads it."""

import json
from unittest.mock import patch

import pytest
from django.core import signing

from tracer.services.clickhouse import attribute_reads
from tracer.services.clickhouse.attribute_reads import (
    AttributeReadSelector,
    _withhold_file_evidence_values,
)
from tracer.services.clickhouse.v2.property_catalog.value_cursor import (
    PROPERTY_CATALOG_VALUE_CURSOR_SALT,
)
from tracer.services.clickhouse.v2.property_catalog.value_reader import (
    PropertyCatalogValueReader,
    _cursor_value_json,
    _holds_file_evidence,
)
from tracer.tests.test_current_property_catalog import SCOPE, Executor, value_row
from tracer.utils.skill_files_read import nonspan_attributes, stored_file_attributes

PRIVATE_PATH = "/Users/example/private/notes.md"
EVIDENCE = json.dumps({"fi.skill.files_read.path": PRIVATE_PATH, "load": "kept"})
EVIDENCE_ONLY = json.dumps({"fi.skill.files_read.path": PRIVATE_PATH})
# The ordinary key the values below are stored under.
KEY = "meta"


def _row(**lanes):
    row = {
        "is_deleted": 0,
        "string_present": 0,
        "string_value": "",
        "legacy_present": 0,
        "legacy_value_raw": "",
    }
    row.update(lanes)
    return row


def test_a_typed_string_value_holding_evidence_is_served_cleaned():
    row = _row(string_present=1, string_value=EVIDENCE)

    _withhold_file_evidence_values([row], KEY)

    assert row["string_present"] == 1
    assert PRIVATE_PATH not in row["string_value"]
    assert json.loads(row["string_value"]) == {"load": "kept"}


def test_a_typed_string_value_that_cannot_be_shown_free_of_evidence_reads_as_empty():
    row = _row(string_present=1, string_value=EVIDENCE[:-2])

    _withhold_file_evidence_values([row], KEY)

    # Still consumed as holding the key, with nothing to serve or match.
    assert row["string_present"] == 1
    assert row["string_value"] == ""


def test_a_legacy_value_is_checked_as_the_value_it_encodes():
    as_text = _row(legacy_present=1, legacy_value_raw=json.dumps(EVIDENCE))
    as_map = _row(legacy_present=1, legacy_value_raw=EVIDENCE_ONLY)

    _withhold_file_evidence_values([as_text, as_map], KEY)

    assert as_text["legacy_present"] == 1
    assert PRIVATE_PATH not in as_text["legacy_value_raw"]
    assert json.loads(json.loads(as_text["legacy_value_raw"])) == {"load": "kept"}
    # A map left with nothing in it is not served.
    assert as_map["legacy_present"] == 0
    assert as_map["legacy_value_raw"] == ""


def test_values_without_evidence_are_left_exactly_as_stored():
    prose = "see files_read for the list"
    rows = [
        _row(string_present=1, string_value=prose),
        _row(string_present=1, string_value=json.dumps({"note": "no evidence"})),
        _row(legacy_present=1, legacy_value_raw=json.dumps(prose)),
        _row(legacy_present=1, legacy_value_raw=json.dumps([1, "two"])),
        _row(legacy_present=1, legacy_value_raw='"plain \\"quoted\\" text"'),
    ]
    before = [dict(row) for row in rows]
    texts = [row["string_value"] for row in rows] + [
        row["legacy_value_raw"] for row in rows
    ]

    _withhold_file_evidence_values(rows, KEY)

    assert rows == before
    after = [row["string_value"] for row in rows] + [
        row["legacy_value_raw"] for row in rows
    ]
    assert all(a is b for a, b in zip(after, texts, strict=True))


def test_a_legacy_value_with_escapes_that_do_not_name_the_namespace_is_not_decoded():
    """Only text that names the namespace once its escapes are resolved is
    decoded, so a large value with escapes and no mark costs no decoding."""
    raw = json.dumps('café "quoted" ' * 10_000)
    row = _row(legacy_present=1, legacy_value_raw=raw)

    with patch.object(json, "loads", wraps=json.loads) as loads:
        _withhold_file_evidence_values([row], KEY)

    loads.assert_not_called()
    assert row["legacy_value_raw"] is raw


def test_a_deleted_row_is_not_read():
    row = _row(is_deleted=1, string_present=1, string_value=EVIDENCE)

    _withhold_file_evidence_values([row], KEY)

    assert row["string_value"] == EVIDENCE


def test_the_property_catalog_leaves_out_values_holding_evidence():
    assert _holds_file_evidence(EVIDENCE, key=KEY)
    assert _holds_file_evidence(EVIDENCE_ONLY, key=KEY)
    assert _holds_file_evidence(("kept", EVIDENCE), key=KEY)
    assert _holds_file_evidence(["kept", EVIDENCE[:-2]], key=KEY)


def test_the_property_catalog_serves_values_without_evidence():
    assert not _holds_file_evidence("plain", key=KEY)
    assert not _holds_file_evidence("see files_read for the list", key=KEY)
    assert not _holds_file_evidence(json.dumps({"note": "no evidence"}), key=KEY)
    assert not _holds_file_evidence(("a", "b"), key=KEY)
    assert not _holds_file_evidence(3, key=KEY)
    assert not _holds_file_evidence(True, key=KEY)


# A log line opening with a bracket is not JSON text; a list cut short is.
BRACKETED_LOG_LINE = "[2026-12-13 05:16:00] files_read: 3 files"
CUT_LIST = "[1, " + EVIDENCE[:-2]


def test_a_bracketed_log_line_is_served_and_a_list_cut_short_is_not():
    rows = [
        _row(string_present=1, string_value=BRACKETED_LOG_LINE),
        _row(string_present=1, string_value=CUT_LIST),
    ]

    _withhold_file_evidence_values(rows, KEY)

    assert rows[0]["string_value"] is BRACKETED_LOG_LINE
    assert rows[1]["string_present"] == 1
    assert rows[1]["string_value"] == ""
    assert not _holds_file_evidence(BRACKETED_LOG_LINE, key=KEY)
    assert _holds_file_evidence(CUT_LIST, key=KEY)


def _replaying_selector(monkeypatch, rows, *, value_read):
    """A selector whose latest-state replay returns *rows*, in a value read or
    in a key read."""
    selector = object.__new__(AttributeReadSelector)
    selector._gates_values = value_read
    monkeypatch.setattr(selector, "_candidate_pair_predicate", lambda ids: ("1", {}))
    monkeypatch.setattr(
        selector, "_single_project_scope_sql", lambda sql, projects, params: sql
    )
    monkeypatch.setattr(selector, "_physical_identity", lambda row: row["id"])
    monkeypatch.setattr(selector, "_execute", lambda *args, **kwargs: rows)
    return selector


@pytest.mark.parametrize("value_read", [False, True], ids=["key-read", "value-read"])
def test_only_a_value_read_checks_the_values_it_replays(monkeypatch, value_read):
    """A key read serves no value, so its rows keep every lane as stored and a
    key keeps its presence and type. A value read checks every lane."""
    rows = [
        _row(id="span-1", string_present=1, string_value=EVIDENCE),
        _row(id="span-2", legacy_present=1, legacy_value_raw=EVIDENCE_ONLY),
    ]
    before = [dict(row) for row in rows]
    selector = _replaying_selector(monkeypatch, rows, value_read=value_read)

    replayed = selector._verify_latest(
        sql=attribute_reads._LATEST_TARGET_SQL,
        project_ids=("project",),
        candidate_ids=("span-1", "span-2"),
        attribute_key=KEY,
    )

    if value_read:
        assert PRIVATE_PATH not in json.dumps(replayed)
        assert replayed[0]["string_present"] == 1
        assert replayed[1]["legacy_present"] == 0
    else:
        assert replayed == before


# Keys that name the namespace only once the ordinary keys above them are
# joined with dots.
JOINED_PATHS = [
    {"x.fi.skill": {"files_read": {"path": PRIVATE_PATH}}, "kept": "yes"},
    {"x": {"y.fi.skill.files_read": {"path": PRIVATE_PATH}}, "kept": "yes"},
    {"x.fi.skill": [{"files_read": {"path": PRIVATE_PATH}}], "kept": "yes"},
    {"x.fi.skill": json.dumps({"files_read": {"path": PRIVATE_PATH}}), "kept": "yes"},
]


@pytest.mark.parametrize("attributes", JOINED_PATHS)
def test_a_key_that_names_the_namespace_once_joined_is_not_served(attributes):
    for read in (nonspan_attributes, stored_file_attributes):
        served = read(attributes)
        assert PRIVATE_PATH not in json.dumps(served)
        assert served["kept"] == "yes"


def test_ordinary_keys_that_only_resemble_the_namespace_once_joined_are_kept():
    attributes = {
        "a.fi": {"skill": {"files_read_count": 3}},
        "x.fi.skill": {"files_reader": "kept"},
        "fi.skill": {"load": {"files_read": 1}},
        "custom": {"files_read": "note"},
        "kept": "yes",
    }

    assert nonspan_attributes(attributes) == attributes


JOINED_TEXT = json.dumps({"files_read": {"path": PRIVATE_PATH}})
# A value read by its key, which names the namespace only once joined to it.
JOINED_VALUES = [
    ("x.fi.skill", JOINED_TEXT),
    (
        "a.fi",
        json.dumps({"skill": {"files_read": {"path": PRIVATE_PATH}}, "load": "kept"}),
    ),
]
# The same shapes under keys that do not join into the namespace.
NEAR_MISS_VALUES = [
    ("x.fi.skill.files_reader", JOINED_TEXT),
    ("x.fi.skill", json.dumps({"files_reader": "kept"})),
    ("a.fi", json.dumps({"skill": {"files_read_count": 3}, "load": "kept"})),
    ("a.fi", json.dumps({"load": {"files_read": 1}})),
]


@pytest.mark.parametrize("key,text", JOINED_VALUES)
def test_a_value_that_names_the_namespace_once_joined_to_its_key_is_not_served(
    key, text
):
    """Both value readers check a value as ``nonspan_attributes`` checks the
    map ``{key: value}``."""
    typed = _row(string_present=1, string_value=text)
    legacy = _row(legacy_present=1, legacy_value_raw=text)
    legacy_text = _row(legacy_present=1, legacy_value_raw=json.dumps(text))

    _withhold_file_evidence_values([typed, legacy, legacy_text], key)

    for row in (typed, legacy, legacy_text):
        assert PRIVATE_PATH not in json.dumps(row)
    assert typed["string_present"] == 1
    assert typed["string_value"] == nonspan_attributes({key: text})[key]
    assert _holds_file_evidence(text, key=key)
    assert _holds_file_evidence(json.loads(text), key=key)
    # Under a key that does not join into the namespace it is ordinary data.
    assert not _holds_file_evidence(text, key=KEY)


@pytest.mark.parametrize("key,text", NEAR_MISS_VALUES)
def test_a_value_that_only_resembles_the_namespace_once_joined_is_served_as_stored(
    key, text
):
    rows = [
        _row(string_present=1, string_value=text),
        _row(legacy_present=1, legacy_value_raw=text),
        _row(legacy_present=1, legacy_value_raw=json.dumps(text)),
    ]
    before = [dict(row) for row in rows]

    _withhold_file_evidence_values(rows, key)

    assert rows == before
    assert rows[0]["string_value"] is text
    assert nonspan_attributes({key: text}) == {key: text}
    assert not _holds_file_evidence(text, key=key)


def test_a_long_path_above_a_key_is_cut_without_changing_what_is_reserved():
    """Only the end of the joined path can name the namespace, so a long key
    above another still joins it in, and the cut path never reads as starting
    with the namespace."""
    joined = {"k" * 10_000: {"x.fi.skill": {"files_read": {"path": PRIVATE_PATH}}}}
    # Not reserved: no dot comes before its "fi". The last 64 characters of the
    # path below it start with the namespace.
    ordinary = "wfi.skill.files_read." + "t" * 43
    kept = {ordinary: {"x": "kept"}, "kept": "yes"}

    assert PRIVATE_PATH not in json.dumps(nonspan_attributes(joined))
    assert nonspan_attributes(kept) is kept


@pytest.mark.parametrize(
    "key,stored",
    [
        (KEY, [EVIDENCE, EVIDENCE_ONLY]),
        ("x.fi.skill", [JOINED_TEXT, json.dumps({"files_read": [PRIVATE_PATH]})]),
    ],
)
def test_a_catalog_cursor_past_values_left_out_carries_none_of_their_text(key, stored):
    """With one value a page, every value on the page is left out, so the
    cursor resumes after a value that was not served: it holds that value by
    its fingerprint alone, and the next read asks for nothing of its text."""
    rows = sorted(map(value_row, stored), key=lambda row: row["value_fingerprint"])
    types = [{"attribute_type": "string"}]
    executor = Executor(types, rows, types, rows[1:])
    reader = PropertyCatalogValueReader(executor, catalog_database="test_index")
    query = {"property_id": f"custom_attribute:{key}", "source": "traces"}

    first = reader.read_page(scope=SCOPE, query=query, page_size=1)

    assert first.values == ()
    assert first.has_more
    payload = signing.loads(first.next_cursor, salt=PROPERTY_CATALOG_VALUE_CURSOR_SALT)
    assert payload["order"] == [1, rows[0]["value_fingerprint"], "~"]
    assert PRIVATE_PATH not in json.dumps(payload)

    second = reader.read_page(
        scope=SCOPE, query=query, page_size=1, cursor_token=first.next_cursor
    )

    assert second.values == ()
    assert not second.has_more
    _sql, params, _options = executor.calls[-1]
    assert params["after_json"] == "~"
    assert PRIVATE_PATH not in json.dumps(params, default=str)
    # Wherever a cursor holds a value with evidence, it holds no text of it.
    held = PropertyCatalogValueReader._decode_value(rows[0])
    assert _cursor_value_json(held, key=key) == "~"
    plain = PropertyCatalogValueReader._decode_value(value_row("plain"))
    assert _cursor_value_json(plain, key=key) == plain.value_json

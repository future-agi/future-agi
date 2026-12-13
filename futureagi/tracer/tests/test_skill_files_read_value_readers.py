"""Attribute value readers serve a stored value the way every other read path
does: text stored under an ordinary key with skill file-read evidence in it is
served cleaned, or not at all, before any count, cursor or search reads it."""

import json

from tracer.services.clickhouse.attribute_reads import _withhold_file_evidence_values
from tracer.services.clickhouse.v2.property_catalog.value_reader import (
    _holds_file_evidence,
)

PRIVATE_PATH = "/Users/example/private/notes.md"
EVIDENCE = json.dumps({"fi.skill.files_read.path": PRIVATE_PATH, "load": "kept"})
EVIDENCE_ONLY = json.dumps({"fi.skill.files_read.path": PRIVATE_PATH})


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

    _withhold_file_evidence_values([row])

    assert row["string_present"] == 1
    assert PRIVATE_PATH not in row["string_value"]
    assert json.loads(row["string_value"]) == {"load": "kept"}


def test_a_typed_string_value_that_cannot_be_shown_free_of_evidence_reads_as_empty():
    row = _row(string_present=1, string_value=EVIDENCE[:-2])

    _withhold_file_evidence_values([row])

    # Still consumed as holding the key, with nothing to serve or match.
    assert row["string_present"] == 1
    assert row["string_value"] == ""


def test_a_legacy_value_is_checked_as_the_value_it_encodes():
    as_text = _row(legacy_present=1, legacy_value_raw=json.dumps(EVIDENCE))
    as_map = _row(legacy_present=1, legacy_value_raw=EVIDENCE_ONLY)

    _withhold_file_evidence_values([as_text, as_map])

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

    _withhold_file_evidence_values(rows)

    assert rows == before
    after = [row["string_value"] for row in rows] + [
        row["legacy_value_raw"] for row in rows
    ]
    assert all(a is b for a, b in zip(after, texts, strict=True))


def test_a_deleted_row_is_not_read():
    row = _row(is_deleted=1, string_present=1, string_value=EVIDENCE)

    _withhold_file_evidence_values([row])

    assert row["string_value"] == EVIDENCE


def test_the_property_catalog_leaves_out_values_holding_evidence():
    assert _holds_file_evidence(EVIDENCE)
    assert _holds_file_evidence(EVIDENCE_ONLY)
    assert _holds_file_evidence(("kept", EVIDENCE))
    assert _holds_file_evidence(["kept", EVIDENCE[:-2]])


def test_the_property_catalog_serves_values_without_evidence():
    assert not _holds_file_evidence("plain")
    assert not _holds_file_evidence("see files_read for the list")
    assert not _holds_file_evidence(json.dumps({"note": "no evidence"}))
    assert not _holds_file_evidence(("a", "b"))
    assert not _holds_file_evidence(3)
    assert not _holds_file_evidence(True)

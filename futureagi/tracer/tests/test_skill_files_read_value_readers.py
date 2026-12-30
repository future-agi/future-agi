"""Attribute value readers serve a stored value the way every other read path
does: text stored under an ordinary key with skill file-read evidence in it is
served cleaned, or not at all, before any count, cursor or search reads it."""

import json

import pytest

from tracer.services.trajectdb.attribute_reads import AttributeReadSelector
from tracer.services.property_catalog.value_reader import (
    _holds_file_evidence,
)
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



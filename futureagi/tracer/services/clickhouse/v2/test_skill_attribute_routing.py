"""Skill span wire-routing contracts; run on the cloud test host."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS, adapt, row_to_tuple

VERSION = "11111111-1111-4111-8111-111111111111"
SECOND_VERSION = "22222222-2222-4222-8222-222222222222"


def _span(attributes, **overrides):
    row = {
        "project_id": str(uuid4()),
        "trace_id": str(uuid4()),
        "id": "0123456789abcdef",
        "name": "skill.load",
        "start_time": datetime(2026, 11, 1, tzinfo=UTC),
        "span_attributes": attributes,
        **overrides,
    }
    return adapt(row)


# (None, None) is the original shape; the host rows lock the contract values
# added in SKILL-LOAD-EMITTER §1.4.
@pytest.mark.parametrize(
    "via,evidence",
    [
        (None, None),
        ("host.claude-code", "agent_read"),
        ("host.codex", "agent_read"),
    ],
)
@pytest.mark.parametrize("cached,root_file", [(True, False), (False, True)])
@pytest.mark.parametrize("encoded", [False, True])
def test_skill_attributes_keep_types_and_flat_dotted_array_keys(
    cached, root_file, encoded, via, evidence
):
    attributes = {
        "fi.skill.version_id": VERSION,
        "fi.skill.version": 3,
        "fi.skill.requested_version": 3,
        "fi.skill.load.cached": cached,
        "fi.skill.load.root_file": root_file,
        "fi.skills.version_ids": [VERSION, SECOND_VERSION],
        "fi.skills.ids": [VERSION],
        "fi.skills.refs": ["policy@v3"],
        "fi.skills.count": 2,
        "fi.skills.truncated": False,
        "fi.context.linked_skill_version_ids": [SECOND_VERSION],
    }
    expected_strings = {"fi.skill.version_id": VERSION}
    if via is not None:
        source = {"fi.skill.load.via": via, "fi.skill.load.evidence": evidence}
        attributes.update(source)
        expected_strings.update(source)
    row = _span(json.dumps(attributes) if encoded else attributes)
    assert row.attrs_string == expected_strings
    assert row.attrs_number == {
        "fi.skill.version": 3.0,
        "fi.skill.requested_version": 3.0,
        "fi.skills.count": 2.0,
    }
    assert row.attrs_bool == {
        "fi.skill.load.cached": int(cached),
        "fi.skill.load.root_file": int(root_file),
        "fi.skills.truncated": 0,
    }
    overflow = json.loads(row.attributes_extra)
    for key in (
        "fi.skills.version_ids",
        "fi.skills.ids",
        "fi.skills.refs",
        "fi.context.linked_skill_version_ids",
    ):
        assert overflow[key] == attributes[key]
        assert key not in row.attrs_string
        assert key not in row.attrs_number
        assert key not in row.attrs_bool
    assert "fi" not in overflow
    assert "fi.skill.load.via" not in overflow
    assert "fi.skill.load.evidence" not in overflow
    wire = dict(zip(CH_INSERT_COLUMNS, row_to_tuple(row), strict=True))
    assert isinstance(wire["attributes_extra"], str)
    assert json.loads(wire["attributes_extra"])["fi.skills.version_ids"] == [
        VERSION,
        SECOND_VERSION,
    ]
    assert "skill_version_ids" not in wire  # Scope stays in attributes_extra only.


# host.codex/local_modification locks the SKILL-LOAD-EMITTER §1.4 failure
# values: a digest mismatch on disk is a failed load with no identity.
@pytest.mark.parametrize(
    "via,error_type",
    [("sdk.read_file", "integrity"), ("host.codex", "local_modification")],
)
def test_failed_load_keeps_scope_without_fabricating_verified_identity(via, error_type):
    attrs = {
        "fi.skill.name": "policy",
        "fi.skill.requested_label": "production",
        "fi.skill.load.via": via,
        "error.type": error_type,
        "gen_ai.agent.name": "reviewer",
        "fi.context.id": VERSION,
        "fi.context.version_id": SECOND_VERSION,
    }
    row = _span(attrs, status="ERROR")
    assert row.status == "ERROR"
    assert row.attrs_string == attrs
    overflow = json.loads(row.attributes_extra)
    for key in ("fi.skill.id", "fi.skill.version_id", "fi.skill.digest"):
        assert key not in row.attrs_string
        assert key not in overflow


def test_files_read_arrays_overflow_and_counts_are_numbers():
    ordinals, hashes = [2, 0], ["a" * 64, "b" * 64]
    row = _span(
        {
            "fi.skill.version_id": VERSION,
            "fi.skill.files_read.ordinal": ordinals,
            "fi.skill.files_read.sha256": hashes,
            "fi.skill.files_read.unmanaged_count": 1,
            "fi.skill.files_read.dropped_count": 0,
        }
    )
    overflow = json.loads(row.attributes_extra)
    assert overflow["fi.skill.files_read.ordinal"] == ordinals
    assert overflow["fi.skill.files_read.sha256"] == hashes
    assert row.attrs_number == {
        "fi.skill.files_read.unmanaged_count": 1.0,
        "fi.skill.files_read.dropped_count": 0.0,
    }
    assert row.attrs_string == {"fi.skill.version_id": VERSION}
    # The ClickHouse readers find each array by its exact quoted key.
    wire = dict(zip(CH_INSERT_COLUMNS, row_to_tuple(row), strict=True))
    assert '"fi.skill.files_read.ordinal"' in wire["attributes_extra"]
    assert '"fi.skill.files_read.sha256"' in wire["attributes_extra"]


def test_adapter_tombstone_retains_full_load_row():
    attrs = {"fi.skill.version_id": VERSION, "fi.skill.name": "policy"}
    row = _span(attrs, deleted=True)
    wire = dict(zip(CH_INSERT_COLUMNS, row_to_tuple(row), strict=True))
    assert wire["is_deleted"] == 1
    assert wire["name"] == "skill.load"
    assert wire["attrs_string"] == attrs
    assert wire["start_time"] == datetime(2026, 11, 1, tzinfo=UTC)

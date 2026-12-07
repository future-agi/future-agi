"""Per-file skill read evidence keeps ordinals, hashes and counts, never paths.

The emitter contract sends only (ordinal, sha256) pairs for managed files and
counts for the rest. Ingest must drop anything else before the span is stored,
in Postgres and in the rows copied to ClickHouse.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.clickhouse.v2.adapter import adapt
from tracer.utils.otel import _convert_single_span
from tracer.utils.skill_files_read import (
    ALLOWED_KEYS,
    DROPPED_COUNT_KEY,
    MAX_ENTRIES,
    ORDINAL_KEY,
    SHA256_KEY,
    UNMANAGED_COUNT_KEY,
    sanitize_skill_files_read,
)

HASH_A = "a" * 64
HASH_B = "0123456789abcdef" * 4
PATHS = [
    "/Users/alice/acme/skills/refund/SKILL.md",
    "C:\\Users\\bob\\globex\\skills\\refund\\references\\api.md",
    "~/.claude/skills/refund/SKILL.md",
    "references/api.md",
    "SKILL.md",
]
BAD_HASHES = [
    "a" * 63,
    "a" * 65,
    "A" * 64,
    " " + "a" * 63,
    "sha256:" + "a" * 57,
    *PATHS,
]
VERSION_ID = "11111111-1111-4111-8111-111111111111"
SKILL_LOAD = {
    "fi.skill.id": "33333333-3333-4333-8333-333333333333",
    "fi.skill.version_id": VERSION_ID,
    "fi.skill.digest": "sha256:" + "e" * 64,
    "fi.skill.name": "refund-policy",
    "fi.skill.version": 3,
}


def clean(**extra):
    return sanitize_skill_files_read({**SKILL_LOAD, **extra})


def files_read(attributes):
    return {key: value for key, value in attributes.items() if key in ALLOWED_KEYS}


def test_span_without_files_read_is_unchanged():
    attributes = dict(SKILL_LOAD)
    assert sanitize_skill_files_read(attributes) is attributes
    assert attributes == SKILL_LOAD


def test_valid_evidence_is_kept_exactly():
    result = sanitize_skill_files_read(
        {
            **SKILL_LOAD,
            ORDINAL_KEY: [2, 0],
            SHA256_KEY: [HASH_A, HASH_B],
            UNMANAGED_COUNT_KEY: 1,
            DROPPED_COUNT_KEY: 0,
        }
    )
    assert result == {
        **SKILL_LOAD,
        ORDINAL_KEY: [2, 0],
        SHA256_KEY: [HASH_A, HASH_B],
        UNMANAGED_COUNT_KEY: 1,
        DROPPED_COUNT_KEY: 0,
    }


def test_decimal_text_ordinals_and_counts_become_integers():
    result = clean(
        **{ORDINAL_KEY: ["3"], SHA256_KEY: [HASH_A], UNMANAGED_COUNT_KEY: "2"}
    )
    assert files_read(result) == {
        ORDINAL_KEY: [3],
        SHA256_KEY: [HASH_A],
        UNMANAGED_COUNT_KEY: 2,
    }


@pytest.mark.parametrize("bad", BAD_HASHES)
def test_any_hash_that_is_not_64_lowercase_hex_drops_both_arrays(bad):
    result = clean(**{ORDINAL_KEY: [0, 1], SHA256_KEY: [HASH_A, bad]})
    assert files_read(result) == {}
    assert bad not in json.dumps(result)


@pytest.mark.parametrize(
    "bad",
    [*PATHS, -1, 1_000_000, True, False, 1.0, 1.5, None, "01", "+1", " 1", "1e3", "٣"],
)
def test_any_ordinal_that_is_not_a_bounded_whole_number_drops_both_arrays(bad):
    result = clean(**{ORDINAL_KEY: [0, bad], SHA256_KEY: [HASH_A, HASH_B]})
    assert files_read(result) == {}


@pytest.mark.parametrize(
    "ordinals,hashes",
    [
        ([0, 1], [HASH_A]),
        ([0], [HASH_A, HASH_B]),
        ([], []),
        (list(range(MAX_ENTRIES + 1)), [HASH_A] * (MAX_ENTRIES + 1)),
        ("[0]", json.dumps([HASH_A])),
        ({"0": 0}, {"0": HASH_A}),
        (0, HASH_A),
        ([0], None),
        (None, [HASH_A]),
    ],
)
def test_malformed_pairs_drop_both_arrays(ordinals, hashes):
    attributes = {**SKILL_LOAD, ORDINAL_KEY: ordinals}
    if hashes is not None:
        attributes[SHA256_KEY] = hashes
    assert files_read(sanitize_skill_files_read(attributes)) == {}


def test_sixty_four_entries_are_the_bound():
    result = clean(
        **{ORDINAL_KEY: list(range(MAX_ENTRIES)), SHA256_KEY: [HASH_A] * MAX_ENTRIES}
    )
    assert result[ORDINAL_KEY] == list(range(MAX_ENTRIES))


@pytest.mark.parametrize("bad", [-1, 2**31, True, 1.5, float("nan"), "x", *PATHS])
def test_counts_must_be_bounded_whole_numbers(bad):
    result = clean(**{UNMANAGED_COUNT_KEY: bad, DROPPED_COUNT_KEY: bad})
    assert files_read(result) == {}


@pytest.mark.parametrize(
    "key",
    [
        "fi.skill.files_read.path",
        "fi.skill.files_read.paths",
        "fi.skill.files_read.name",
        "fi.skill.files_read.ordinal.0",
        "fi.skill.files_read.sha256.0",
        "fi.skill.files_read.",
        "fi.skill.files_read.ORDINAL",
    ],
)
def test_other_files_read_keys_are_dropped(key):
    result = clean(**{key: PATHS[0], ORDINAL_KEY: [0], SHA256_KEY: [HASH_A]})
    assert key not in result
    assert files_read(result) == {ORDINAL_KEY: [0], SHA256_KEY: [HASH_A]}
    assert PATHS[0] not in json.dumps(result)


def test_only_files_read_keys_are_touched():
    unrelated = {"fi.skill.load.root_file": True, "fi.skill.files": 2}
    result = sanitize_skill_files_read(
        {**SKILL_LOAD, **unrelated, "fi.skill.files_read.path": PATHS[0]}
    )
    assert result == {**SKILL_LOAD, **unrelated}


def _span(attributes):
    return {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "name": "skill.load",
        "scope": {"name": "futureagi.skills"},
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024600000000000,
        "status": "UNSET",
        "attributes": dict(attributes),
    }


def _stored(attributes):
    """The Postgres row and the ClickHouse row a span would become."""
    project = SimpleNamespace(id="project", trace_type="observe")
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        row = _convert_single_span(
            _span(attributes), {("test", "org", "observe"): project}, {}, "org"
        )["observation_span"]
    ch = adapt(
        {
            "project_id": "44444444-4444-4444-8444-444444444444",
            "trace_id": row["trace_id"],
            "id": row["id"],
            "name": row["name"],
            "observation_type": row["observation_type"],
            "start_time": row["start_time"],
            "status": row["status"],
            "span_attributes": row["span_attributes"],
        }
    )
    return row, ch


@pytest.mark.parametrize("path", PATHS)
def test_no_path_from_the_emitter_is_stored_end_to_end(path):
    attributes = {
        **SKILL_LOAD,
        ORDINAL_KEY: [0, 1],
        SHA256_KEY: [HASH_A, path],
        "fi.skill.files_read.path": [path],
        "fi.skill.files_read.name": path.rsplit("/", 1)[-1],
        "fi.skill.files_read.ordinal.0": path,
        UNMANAGED_COUNT_KEY: path,
    }
    row, ch = _stored(attributes)
    stored = json.dumps(
        {
            "postgres": row["span_attributes"],
            "eval": row["eval_attributes"],
            "attrs_string": ch.attrs_string,
            "attrs_number": ch.attrs_number,
            "attrs_bool": ch.attrs_bool,
            "attributes_extra": ch.attributes_extra,
        },
        default=str,
    )
    assert path not in stored
    assert json.dumps(path)[1:-1] not in stored
    assert "files_read" not in stored
    # The verified load itself is still stored.
    assert row["span_attributes"]["fi.skill.version_id"] == VERSION_ID


def test_valid_evidence_lands_in_attributes_extra_and_attrs_number():
    attributes = {
        **SKILL_LOAD,
        ORDINAL_KEY: [1, 0],
        SHA256_KEY: [HASH_B, HASH_A],
        UNMANAGED_COUNT_KEY: 2,
        DROPPED_COUNT_KEY: 3,
    }
    row, ch = _stored(attributes)
    assert row["span_attributes"][ORDINAL_KEY] == [1, 0]
    assert row["span_attributes"][SHA256_KEY] == [HASH_B, HASH_A]
    overflow = json.loads(ch.attributes_extra)
    assert overflow[ORDINAL_KEY] == [1, 0]
    assert overflow[SHA256_KEY] == [HASH_B, HASH_A]
    assert ch.attrs_number[UNMANAGED_COUNT_KEY] == 2.0
    assert ch.attrs_number[DROPPED_COUNT_KEY] == 3.0
    for key in (ORDINAL_KEY, SHA256_KEY):
        assert key not in ch.attrs_string and key not in ch.attrs_number

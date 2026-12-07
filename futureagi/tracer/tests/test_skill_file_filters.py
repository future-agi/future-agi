"""skill.file: per-file read evidence as a SKILL filter and a load column.

Unit cases pin the SQL shape and validation. Integration cases run the
production SQL on an isolated ClickHouse database. The Postgres resolution of
filter values to keys is covered in model_hub's test_runtime_files.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest

from tracer.services.clickhouse.query_builders import filters
from tracer.services.clickhouse.query_builders.filters import (
    SKILL_FILES_READ_KEYS_SQL,
    SkillEvidenceWindow,
    validate_skill_filter_groups,
    validate_skill_filter_item,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.skill_runtime import (
    SkillRuntimeQueryBuilder,
)
from tracer.tests import test_skill_filters as evidence

skill_query_client = evidence.skill_query_client
skill = evidence.skill
PROJECT, VERSION = evidence.PROJECT, evidence.VERSION
START, END = evidence.START, evidence.END
IDENTITIES = [(evidence.SKILL, VERSION, evidence.DIGEST)]
HASH_0, HASH_1 = "0" * 63 + "a", "1" * 63 + "b"
FILES_READ_COLUMNS = (
    "files_read_ordinals",
    "files_read_sha256",
    "files_read_unmanaged",
    "files_read_dropped",
)
ORDINALS_READ = "JSONExtractArrayRaw(attributes_extra, 'fi.skill.files_read.ordinal')"
HASHES_READ = "JSONExtractArrayRaw(attributes_extra, 'fi.skill.files_read.sha256')"
# A key page row as the nomination statement returns it.
KEY_ROW = {
    "project_id": PROJECT,
    "trace_id": "trace",
    "id": "span",
    "observation_type": "unknown",
    "service_name": "support",
    "skill_hour": 0,
}


def flat(sql):
    return " ".join(sql.split())


def fixed_keys(monkeypatch, keys):
    calls = []

    def resolve(values, project_ids):
        calls.append((list(values), list(project_ids)))
        return list(keys)

    monkeypatch.setattr(filters, "resolve_skill_file_keys", resolve)
    return calls


def test_default_live_rows_are_unchanged():
    compiler = ClickHouseFilterBuilderV2(project_id=PROJECT)
    default = compiler.skill_live_rows_sql()
    assert compiler.skill_live_rows_sql(files_read=False) == default
    assert "files_read" not in default
    assert "files_read" not in compiler.skill_live_rows_sql(failed=True)


def test_files_read_columns_come_from_the_winning_revision():
    compiler = ClickHouseFilterBuilderV2(project_id=PROJECT)
    sql = flat(compiler.skill_live_rows_sql(files_read=True))
    projection = sql.split(" FROM (", 1)[0]
    for column in FILES_READ_COLUMNS:
        assert column in projection
        # Elected with argMax like every other load field.
        assert f", _version) AS {column}," in sql
    assert "argMax(if(position(attributes_extra, '\"fi.skill.files_read." in sql
    assert ORDINALS_READ in sql and HASHES_READ in sql
    for count in ("unmanaged_count", "dropped_count"):
        assert f"argMax(attrs_number['fi.skill.files_read.{count}'], _version)" in sql
    # No path-like attribute is ever read.
    assert "files_read.path" not in sql and "files_read.name" not in sql


def test_failed_loads_have_no_files_read():
    compiler = ClickHouseFilterBuilderV2(project_id=PROJECT)
    with pytest.raises(ValueError, match="no file read evidence"):
        compiler.skill_live_rows_sql(failed=True, files_read=True)
    builder = SkillRuntimeQueryBuilder(project_ids=[PROJECT], start=START, end=END)
    with pytest.raises(ValueError, match="no file read evidence"):
        builder.build_usage_loads(
            identities=[], skill_names=["refund"], failed=True, files_read=True
        )


@pytest.mark.parametrize("ordinal", ["0", "63", "999999"])
def test_file_values_name_a_version_and_ordinal(ordinal):
    value = f"{VERSION}:{ordinal}"
    validate_skill_filter_item(skill("file", value))
    validate_skill_filter_item(skill("file", [value], "in"))


@pytest.mark.parametrize(
    "value",
    [
        "references/api.md",
        "/Users/alice/acme/SKILL.md",
        f"{VERSION}:references/api.md",
        f"{VERSION}:-1",
        f"{VERSION}:01",
        f"{VERSION}:1000000",
        f"{VERSION.upper()}:0",
        f"{VERSION}:0:{HASH_0}",
        f" {VERSION}:0",
        VERSION,
        "٣",
    ],
)
def test_other_file_values_are_rejected_without_echo(value):
    for item in (skill("file", value), skill("file", [f"{VERSION}:0", value], "in")):
        with pytest.raises(ValueError) as error:
            validate_skill_filter_item(item)
        assert str(error.value) == "Invalid value for skill.file"


@pytest.mark.parametrize("op", ["not_in", "not_equals", "contains"])
def test_file_filters_are_positive_membership_only(op):
    value = [f"{VERSION}:0"] if op == "not_in" else f"{VERSION}:0"
    with pytest.raises(ValueError, match="Unsupported type or operator"):
        validate_skill_filter_item(skill("file", value, op))


def test_failed_groups_reject_file_filters(monkeypatch):
    calls = fixed_keys(monkeypatch, [])
    items = [skill("load_result", "failed"), skill("file", f"{VERSION}:0")]
    with pytest.raises(ValueError, match="Failed loads have no version"):
        validate_skill_filter_groups(items)
    with pytest.raises(UnsupportedFilterShapeError):
        evidence.compile_filters(items)
    assert calls == []


def test_file_filter_compiles_to_project_qualified_keys(monkeypatch):
    key = f"{PROJECT}:{VERSION}:1:{HASH_1}"
    calls = fixed_keys(monkeypatch, [key])
    sql, params = evidence.compile_filters(
        [skill("version_id", VERSION), skill("file", f"{VERSION}:1")]
    )
    assert calls == [([f"{VERSION}:1"], [PROJECT])]
    evidence.assert_skill_span_source(sql)
    sql = flat(sql)
    assert f"hasAny({SKILL_FILES_READ_KEYS_SQL}, %(" in sql
    assert "concat(toString(project_id), ':', skill_version_id, ':'" in sql
    # A list binds as an Array literal; a tuple would not.
    assert [key] in params.values()
    for column in FILES_READ_COLUMNS:
        assert column in sql


def test_unresolved_file_filter_matches_nothing(monkeypatch):
    fixed_keys(monkeypatch, [])
    sql, _ = evidence.compile_filters([skill("file", f"{VERSION}:1")])
    sql = flat(sql)
    assert "WHERE 0 = 1" in sql
    assert "hasAny(" not in sql


def test_file_filter_is_not_available_on_sampled_reads(monkeypatch):
    fixed_keys(monkeypatch, [f"{PROJECT}:{VERSION}:1:{HASH_1}"])
    items = [skill("file", f"{VERSION}:1")]
    with pytest.raises(UnsupportedFilterShapeError, match="sampled reads"):
        evidence.compile_filters(items, table="sampling_source")


def test_other_skill_filters_do_not_read_files(monkeypatch):
    fixed_keys(monkeypatch, [])
    sql, _ = evidence.compile_filters([skill("version_id", VERSION)])
    assert "files_read" not in sql


def test_cohort_rows_read_files_only_for_a_file_filter(monkeypatch):
    key = f"{PROJECT}:{VERSION}:1:{HASH_1}"
    fixed_keys(monkeypatch, [key])
    identities = ((PROJECT, evidence.SKILL, VERSION, evidence.DIGEST),)
    compiler = ClickHouseFilterBuilderV2(project_id=PROJECT)

    def cohort(items):
        sql, params = compiler.skill_cohort_rows_sql(
            items, dimension="skill_version", verified_identities=identities
        )
        return flat(sql), params

    plain, _ = cohort([skill("version_id", VERSION)])
    assert "files_read" not in plain
    sql, params = cohort([skill("file", f"{VERSION}:1")])
    assert "AS files_read_ordinals" in sql and "hasAny(" in sql
    assert [key] in params.values()


def test_replay_pages_read_files_only_on_request():
    compiler = ClickHouseFilterBuilderV2(project_id=PROJECT)
    window = SkillEvidenceWindow.from_bounds(START, END)

    def replays(**kwargs):
        pages = compiler.iter_skill_load_replays(
            lambda sql, params: [KEY_ROW], skill_window=window, **kwargs
        )
        return [sql for sql, _ in pages]

    assert all("files_read" not in sql for sql in replays())
    [sql] = replays(files_read=True)
    assert "AS files_read_ordinals" in sql


def test_usage_loads_read_files_only_on_request():
    builder = SkillRuntimeQueryBuilder(project_ids=[PROJECT], start=START, end=END)

    def statements(**kwargs):
        sql, pages = builder.build_usage_loads(
            identities=IDENTITIES, skill_names=["refund"], **kwargs
        )
        return [sql, *(page for page, _ in pages.statements(sql, lambda *a: [KEY_ROW]))]

    default = statements()
    assert len(default) == 2
    assert all("files_read" not in sql for sql in default)
    assert statements(files_read=False) == default
    with_files = statements(files_read=True)
    assert len(with_files) == 2
    assert all("AS files_read_ordinals" in sql for sql in with_files)


def file_load(project, label, *, ordinals=None, hashes=None, **overrides):
    row = evidence.span_row(project, label, **overrides)
    attributes = dict(row["span_attributes"])
    if ordinals is not None:
        attributes["fi.skill.files_read.ordinal"] = ordinals
    if hashes is not None:
        attributes["fi.skill.files_read.sha256"] = hashes
    row["span_attributes"] = attributes
    return row


@pytest.mark.integration
def test_file_filter_matches_only_the_exact_hash_on_the_winning_revision(
    skill_query_client, monkeypatch
):
    client = skill_query_client
    project, other_project = str(uuid4()), str(uuid4())
    later = START + timedelta(seconds=1)
    revised = file_load(project, "revised", ordinals=[1], hashes=[HASH_1])
    plain = evidence.span_row(project, "revised")["span_attributes"]
    deleted = file_load(project, "deleted", ordinals=[1], hashes=[HASH_1])
    tombstone = {"name": "", "span_attributes": {}, "deleted": True}
    rows = [
        file_load(project, "match", ordinals=[0, 1], hashes=[HASH_0, HASH_1]),
        # One hex character away from the published hash.
        file_load(project, "near", ordinals=[1], hashes=[HASH_1[:-1] + "c"]),
        file_load(project, "other-file", ordinals=[0], hashes=[HASH_0]),
        file_load(project, "unequal", ordinals=[0, 1], hashes=[HASH_1]),
        file_load(
            project,
            "paths",
            ordinals=["references/api.md", "1"],
            hashes=["/Users/alice/acme/SKILL.md", f'"{HASH_1}"'],
        ),
        file_load(project, "no-evidence"),
        # A later revision without evidence wins over the earlier one.
        revised,
        {**revised, "span_attributes": plain, "created_at": later},
        deleted,
        {**deleted, **tombstone, "created_at": later},
        # The same evidence in another project never matches this project's key.
        file_load(other_project, "foreign", ordinals=[1], hashes=[HASH_1]),
    ]
    evidence.insert_rows(client, rows)
    fixed_keys(monkeypatch, [f"{project}:{VERSION}:1:{HASH_1}"])
    match = evidence.trace_ids("match")
    selected = [skill("file", [f"{VERSION}:1"], "in")]
    assert evidence.matching_traces(client, project, selected) == match
    assert evidence.matching_traces(client, other_project, selected) == set()
    # Correlated with the other selectors of the same load row.
    with_agent = [skill("agent", "A"), *selected]
    assert evidence.matching_traces(client, project, with_agent) == match
    other_agent = [skill("agent", "B"), *selected]
    assert evidence.matching_traces(client, project, other_agent) == set()


@pytest.mark.integration
def test_usage_loads_return_only_sanitized_entries(skill_query_client):
    client = skill_query_client
    project = str(uuid4())
    rows = [
        file_load(project, "match", ordinals=[1, 0], hashes=[HASH_1, HASH_0]),
        file_load(
            project,
            "paths",
            ordinals=["references/api.md", 2],
            hashes=["/Users/alice/acme/SKILL.md", HASH_1],
        ),
        file_load(project, "no-evidence"),
    ]
    rows[0]["span_attributes"]["fi.skill.files_read.unmanaged_count"] = 2
    rows[0]["span_attributes"]["fi.skill.files_read.dropped_count"] = 1
    evidence.insert_rows(client, rows)
    builder = SkillRuntimeQueryBuilder(project_ids=[project], start=START, end=END)
    sql, params = builder.build_usage_loads(
        identities=IDENTITIES, skill_names=["refund"], files_read=True
    )
    result = client.query(sql, parameters=dict(params)).named_results()
    loads = {row["trace_id"]: row for row in result}
    match = loads[evidence.trace_id("match")]
    assert list(match["files_read_ordinals"]) == [1, 0]
    assert list(match["files_read_sha256"]) == [HASH_1, HASH_0]
    assert (match["files_read_unmanaged"], match["files_read_dropped"]) == (2, 1)
    paths = loads[evidence.trace_id("paths")]
    assert list(paths["files_read_ordinals"]) == [-1, 2]
    assert list(paths["files_read_sha256"]) == ["", HASH_1]
    empty = loads[evidence.trace_id("no-evidence")]
    assert list(empty["files_read_ordinals"]) == []
    assert list(empty["files_read_sha256"]) == []
    assert "/Users/alice" not in repr(loads)

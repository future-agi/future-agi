"""Per-file query contracts against elected skill.load revisions."""

from datetime import timedelta
from uuid import uuid4

import pytest

from tracer.services.clickhouse.query_builders import filters
from tracer.services.clickhouse.query_builders.filters import (
    SKILL_COUNT_ONLY_SQL,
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
KEY_ROW = {
    "project_id": PROJECT,
    "trace_id": "trace",
    "id": "span",
    "observation_type": "unknown",
    "service_name": "support",
    "skill_hour": 0,
}


def file_key(project, ordinal):
    return (project, evidence.SKILL, VERSION, evidence.DIGEST, str(ordinal))


def fixed_keys(monkeypatch, keys):
    calls = []

    def resolve(values, project_ids):
        calls.append((list(values), list(project_ids)))
        return list(keys)

    monkeypatch.setattr(filters, "resolve_skill_file_keys", resolve)
    return calls


def test_file_evidence_comes_from_the_winning_revision():
    compiler = ClickHouseFilterBuilderV2(project_id=PROJECT)
    assert "AS files_read_dropped" not in compiler.skill_live_rows_sql()
    assert SKILL_COUNT_ONLY_SQL in compiler.skill_live_rows_sql()
    sql = compiler.skill_live_rows_sql(files_read=True)
    for column in ("ordinals", "unmanaged", "dropped"):
        assert f", _version) AS files_read_{column}," in sql
    assert "files_read.path" not in sql and "files_read.name" not in sql
    with pytest.raises(ValueError, match="no file read evidence"):
        compiler.skill_live_rows_sql(failed=True, files_read=True)


@pytest.mark.parametrize("ordinal", ["0", "32", "999999"])
def test_file_values_name_a_version_and_ordinal(ordinal):
    value = f"{VERSION}:{ordinal}"
    validate_skill_filter_item(skill("file", value))
    validate_skill_filter_item(skill("file", [value], "in"))


@pytest.mark.parametrize(
    "value",
    [
        "references/api.md",
        f"{VERSION}:-1",
        f"{VERSION}:01",
        f"{VERSION}:1000000",
        VERSION,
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


def test_file_filters_require_a_resolved_file_and_successful_live_source(monkeypatch):
    calls = fixed_keys(monkeypatch, [])
    selector = skill("file", f"{VERSION}:1")
    with pytest.raises(ValueError, match="Failed loads have no version"):
        validate_skill_filter_groups([skill("load_result", "failed"), selector])
    sql, _ = evidence.compile_filters([selector])
    assert "countIf(0 = 1) > 0" in sql and "hasAny(" not in sql
    assert calls == [([f"{VERSION}:1"], [PROJECT])]
    fixed_keys(monkeypatch, [file_key(PROJECT, 1)])
    with pytest.raises(UnsupportedFilterShapeError, match="sampled reads"):
        evidence.compile_filters([selector], table="sampling_source")
    compiler = ClickHouseFilterBuilderV2(project_id=PROJECT)
    sql, params = compiler.skill_cohort_rows_sql(
        [selector],
        dimension="skill_version",
        verified_identities=((PROJECT, *IDENTITIES[0]),),
    )
    assert "AS files_read_dropped" in sql and "hasAny(" in sql
    assert [file_key(PROJECT, 1)] in params.values()


def test_paged_and_unpaged_reads_use_the_same_file_projection():
    builder = SkillRuntimeQueryBuilder(project_ids=[PROJECT], start=START, end=END)
    for include in (False, True):
        sql, pages = builder.build_usage_loads(
            identities=IDENTITIES, skill_names=["refund"], files_read=include
        )
        [(replay, _)] = pages.statements(sql, lambda *args: [KEY_ROW])
        for statement in (sql, replay):
            assert ("AS files_read_dropped" in statement) == include
            assert (SKILL_COUNT_ONLY_SQL in statement) != include
    with pytest.raises(ValueError, match="no file read evidence"):
        builder.build_usage_loads(
            identities=[], skill_names=[], failed=True, files_read=True
        )


def file_load(project, label, ordinals=None, **attrs):
    row = evidence.span_row(project, label)
    if ordinals is not None:
        row["span_attributes"]["fi.skill.files_read.ordinal"] = ordinals
    row["span_attributes"].update(attrs)
    return row


@pytest.mark.integration
def test_file_filter_matches_only_a_valid_ordinal_on_the_winning_revision(
    skill_query_client, monkeypatch
):
    client = skill_query_client
    project, foreign = str(uuid4()), str(uuid4())
    later = START + timedelta(seconds=1)
    revised = file_load(project, "revised", [1])
    deleted = file_load(project, "deleted", [1])
    rows = [
        file_load(project, "match", list(range(32))),
        file_load(project, "oversized", list(range(33))),
        file_load(project, "other-file", [0]),
        file_load(project, "invalid", [1, "private/path"]),
        file_load(project, "wrong-version", [1], **{"fi.skill.digest": "wrong"}),
        revised,
        {
            **revised,
            "span_attributes": file_load(project, "revised")["span_attributes"],
            "created_at": later,
        },
        deleted,
        {**deleted, "span_attributes": {}, "created_at": later, "deleted": True},
        file_load(foreign, "foreign", [1]),
    ]
    evidence.insert_rows(client, rows)
    fixed_keys(monkeypatch, [file_key(project, 1)])
    selected = [skill("file", [f"{VERSION}:1"], "in")]
    expected = evidence.trace_ids("match")
    assert evidence.matching_traces(client, project, selected) == expected
    assert evidence.matching_traces(client, foreign, selected) == set()
    other_agent = [skill("agent", "B"), *selected]
    assert evidence.matching_traces(client, project, other_agent) == set()


@pytest.mark.integration
def test_file_membership_and_series_use_the_logical_load(
    skill_query_client, monkeypatch
):
    client = skill_query_client
    project = str(uuid4())
    evidence.insert_rows(
        client,
        [
            file_load(project, "together", [0, 1]),
            file_load(project, "apart", [0]),
            file_load(project, "apart", [1]),
            file_load(project, "separate", [0]),
            file_load(
                project, "separate", [1], **{"fi.skill.load.evidence": "agent_read"}
            ),
            file_load(project, "legacy"),
        ],
    )
    monkeypatch.setattr(
        filters,
        "resolve_skill_file_keys",
        lambda values, projects: [
            file_key(project, int(v.split(":")[1])) for v in values
        ],
    )
    selected = [skill("file", f"{VERSION}:{i}") for i in (0, 1)]
    expected = evidence.trace_ids("together", "apart")
    assert evidence.matching_traces(client, project, selected) == expected
    builder = SkillRuntimeQueryBuilder(project_ids=[project], start=START, end=END)
    sql, binds = builder.compiler.skill_cohort_rows_sql(
        selected,
        dimension="skill_file",
        verified_identities=((project, *IDENTITIES[0]),),
    )
    rows = client.query(sql, parameters={**builder.params, **binds}).named_results()
    assert sorted((r["trace_id"], r["cohort_key"]) for r in rows) == sorted(
        (trace, f"{VERSION}:{i}") for trace in expected for i in (0, 1)
    )
    sql, params = builder.build_observed_files(verified_identities=IDENTITIES, limit=10)
    pairs = client.query(sql, parameters=params).named_results()
    assert {(r["value"], r["ordinal"]) for r in pairs} == {(VERSION, 0), (VERSION, 1)}


@pytest.mark.integration
def test_evidence_selection_does_not_change_the_load_hour(skill_query_client):
    project = str(uuid4())
    late = {**file_load(project, "load", [1]), "start_time": END + timedelta(seconds=1)}
    evidence.insert_rows(skill_query_client, [file_load(project, "load", [0]), late])
    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=START, end=END + timedelta(hours=1)
    )
    for selected in ([], [skill("evidence", ["delivered"], "in")]):
        sql, binds = builder.compiler.skill_cohort_rows_sql(
            selected,
            dimension="skill_version",
            verified_identities=((project, *IDENTITIES[0]),),
        )
        [row] = skill_query_client.query(
            sql, parameters={**builder.params, **binds}
        ).named_results()
        assert row["start_time"].timestamp() == START.timestamp()


@pytest.mark.integration
def test_unmanaged_only_is_not_evidence_of_a_load(skill_query_client):
    client = skill_query_client
    project = str(uuid4())
    rows = [
        file_load(
            project,
            "managed",
            [0],
            **{"fi.skill.files_read.unmanaged_count": 4, "fi.skill.load.cached": True},
        ),
        file_load(project, "managed", [1], **{"fi.skill.load.cached": True}),
        file_load(project, "unmanaged", **{"fi.skill.files_read.unmanaged_count": 3}),
        file_load(project, "legacy"),
    ]
    evidence.insert_rows(client, rows)
    selected = [skill("evidence", ["delivered"], "in")]
    expected = evidence.trace_ids("managed", "legacy")
    assert evidence.matching_traces(client, project, selected) == expected
    builder = SkillRuntimeQueryBuilder(project_ids=[project], start=START, end=END)
    sql, params = builder.build_usage_loads(
        identities=IDENTITIES, skill_names=["refund"], files_read=True
    )
    batches = list(client.query(sql, parameters=dict(params)).named_results())
    assert sum(row["files_read_unmanaged"] for row in batches) == 7
    sql, binds = builder.compiler.skill_cohort_rows_sql(
        selected,
        dimension="skill_version",
        verified_identities=((project, *IDENTITIES[0]),),
    )
    params = {**builder.params, **builder.skill_window.params, **binds}
    cohorts = list(client.query(sql, parameters=params).named_results())
    assert len(cohorts) == 2 and {r["trace_id"] for r in cohorts} == expected
    sql, params = builder.build_cohort_metrics(
        skill_id=evidence.SKILL, version_id=VERSION, digest=evidence.DIGEST
    )
    [metrics] = client.query(sql, parameters=dict(params)).named_results()
    assert metrics["loads"] == metrics["traces"] == 2
    assert metrics["cached_share"] == 0.5

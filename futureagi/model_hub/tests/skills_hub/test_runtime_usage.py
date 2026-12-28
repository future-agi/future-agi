"""Core runtime reads; cloud-only Postgres/ClickHouse validation."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.services.skills_hub import runtime_api
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.runtime_usage import (
    ProjectScope,
    core_metrics,
    read_runtime_statement,
)
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_builders import skill_runtime
from tracer.services.clickhouse.v2.query_builders.skill_runtime import (
    MEMBER_LOAD_LIMIT,
    MEMBER_TRACE_ID_MAX_LENGTH,
    RuntimeDependencyUnavailable,
    RuntimeReadSession,
    SkillRuntimeQueryBuilder,
)
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.test_skill_filters import assert_skill_span_source

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
END = START + timedelta(hours=1)
SKILL = "22222222-2222-4222-8222-222222222222"
VERSION = "11111111-1111-4111-8111-111111111111"
DIGEST = "sha256:" + "a" * 64


def builder(project):
    return SkillRuntimeQueryBuilder(project_ids=[project], start=START, end=END)


def test_project_scope_caps_only_readable_ids_and_exposes_no_names():
    ids = [str(uuid4()) for _ in range(63)]
    scope = ProjectScope.select(workspace_ids=ids, readable_ids=ids[:61])
    assert len(scope.project_ids) == 50 and scope.truncated is True
    assert scope.unreadable_projects == 2
    assert set(scope.project_ids).issubset(ids[:61])
    assert not hasattr(scope, "unreadable_names")


@pytest.mark.parametrize("requested", [["private"], ["foreign"]])
def test_explicit_unreadable_and_foreign_project_have_same_error(requested):
    with pytest.raises(SkillsHubError) as error:
        ProjectScope.select(
            workspace_ids=["public", "private"],
            readable_ids=["public"],
            requested_ids=requested,
        )
    assert error.value.code == "project_not_readable" and error.value.status == 403


def test_empty_authorized_scope_cannot_become_unscoped_sql():
    with pytest.raises(ValueError):
        SkillRuntimeQueryBuilder(project_ids=[], start=START, end=END)


def test_missing_dependency_fails_closed_instead_of_reimplementing_live_semantics():
    query = builder(str(uuid4()))
    query.compiler = object()
    with pytest.raises(RuntimeDependencyUnavailable):
        query.build_library_counts(verified_identities=[])


def test_library_sql_scopes_span_candidates_and_winners_to_authorized_projects():
    project = str(uuid4())
    sql, params = builder(project).build_library_counts(
        verified_identities=[(SKILL, VERSION, DIGEST)]
    )
    assert_skill_span_source(sql)
    assert sql.count("project_id IN %(project_ids)s") >= 2
    assert "uniqExact(tuple(project_id, trace_id))" in sql
    assert "SETTINGS" in sql
    assert params["project_ids"] == (project,)
    assert sql.count("%(verified_identities)s") == 1
    assert DIGEST not in sql and params["verified_identities"] == [
        (SKILL, VERSION, DIGEST)
    ]


@pytest.mark.parametrize(
    "table,guard",
    [
        ("tracer_eval_logger", "raw_eval_logger._peerdb_is_deleted"),
        ("tracer_eval_logger_v2", "raw_eval_logger.is_deleted"),
    ],
)
def test_eval_coverage_reads_configured_live_results(settings, table, guard):
    settings.CH25_EVAL_LOGGER_TABLE = table
    project, trace, config = (str(uuid4()) for _ in range(3))
    sql, params = builder(project).build_usage_evals(
        config_ids=[config], members=[(project, trace)]
    )
    assert f"FROM {table} AS raw_eval_logger FINAL" in sql
    assert guard + " = 0" in sql
    assert params["config_ids"] == [config] and params["trace_ids"] == [trace]


@pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_eval_read_compares_typed_keys_and_drops_ids_no_eval_can_have(settings, table):
    settings.CH25_EVAL_LOGGER_TABLE = table
    project, trace, config = (str(uuid4()) for _ in range(3))
    # Trace ids are free text on a span. One that is not a UUID's own text can
    # match no eval row, and would fail the typed read for the whole cohort.
    others = ["trace-1", "a" * 32, f"{{{trace}}}", trace + "\n"]
    sql, params = builder(project).build_usage_evals(
        config_ids=[config], members=[(project, value) for value in [trace, *others]]
    )
    assert params["trace_ids"] == [trace]
    where = sql.split("WHERE", 1)[1]
    assert "raw_eval_logger.custom_eval_config_id IN (" in where
    assert "raw_eval_logger.trace_id IN (" in where
    # A key column inside a function is hidden from the primary index.
    assert "toString(" not in where


def test_agent_filter_rejects_foreign_project_and_binds_names():
    project = str(uuid4())
    query = builder(project)
    with pytest.raises(ValueError):
        query.build_cohort_metrics(
            skill_id=SKILL,
            version_id=VERSION,
            digest=DIGEST,
            agent=(str(uuid4()), "", ""),
        )
    sql, params = query.build_cohort_metrics(
        skill_id=SKILL,
        version_id=VERSION,
        digest=DIGEST,
        agent=(project, "service'", "agent'"),
    )
    assert "agent'" not in sql and "service'" not in sql
    assert params["agent"] == "agent'"


def test_one_deadline_is_shared_and_sent_to_the_server():
    class Service:
        def __init__(self):
            self.calls = []

        def execute_ch_query(self, *args, **kwargs):
            self.calls.append(kwargs)
            return "result"

    service = Service()
    deadline = ReadDeadline.start(1000)
    session = RuntimeReadSession(service, deadline=deadline)
    assert session.execute(("SELECT 1", {})) == "result"
    assert session.execute(("SELECT 2", {})) == "result"
    assert all(0 < call["server_execution_cap_ms"] <= 1000 for call in service.calls)
    assert (
        service.calls[1]["server_execution_cap_ms"]
        <= service.calls[0]["server_execution_cap_ms"]
    )


def test_deadline_and_sentinel_are_typed_failures_not_empty_successes():
    class Expired:
        def execute(self, statement):
            raise ReadDeadlineExceeded("private diagnostic")

    with pytest.raises(SkillsHubError) as error:
        read_runtime_statement(Expired(), ("query", {}))
    assert error.value.code == "runtime_read_budget_exceeded"
    assert "private" not in error.value.message
    oversized = SimpleNamespace(
        execute=lambda statement: SimpleNamespace(data=[{}], row_count=10001)
    )
    with pytest.raises(SkillsHubError) as error:
        read_runtime_statement(oversized, ("query", {}), max_rows=10000)
    assert error.value.code == "runtime_read_too_large"


def test_programming_error_is_not_disguised_as_no_loads():
    class Broken:
        def execute(self, statement):
            raise ValueError("bad builder")

    with pytest.raises(ValueError, match="bad builder"):
        read_runtime_statement(Broken(), ("query", {}))


@pytest.fixture(scope="module")
def runtime_ch():
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_owned_database,
        _open_ch_test_http_client,
    )

    with _ch_test_owned_database("test_skill_runtime_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            yield client
        finally:
            client.close()


def span(project, trace, **changes):
    return {
        "project_id": project,
        "trace_id": trace,
        "id": uuid4().hex[:16],
        "parent_span_id": "root",
        "name": "skill.load",
        "status": "OK",
        "observation_type": "unknown",
        "service_name": "support",
        "latency_ms": 7,
        "start_time": START,
        "end_time": START + timedelta(milliseconds=7),
        "created_at": START,
        "updated_at": START,
        "cost": 0.1,
        "total_tokens": 1,
        "span_attributes": {
            "fi.skill.id": SKILL,
            "fi.skill.version_id": VERSION,
            "fi.skill.version": 1,
            "fi.skill.name": "support",
            "fi.skill.digest": DIGEST,
            "fi.skill.load.evidence": "delivered",
            "gen_ai.agent.name": "worker",
        },
        **changes,
    }


def execute(client, statement):
    sql, params = statement
    return list(client.query(sql, parameters=params).named_results())


@pytest.mark.integration
def test_filter_values_are_live_verified_keyset_pages(runtime_ch):
    project, foreign = str(uuid4()), str(uuid4())
    identities = [(SKILL, VERSION, DIGEST)]
    first, second, wrong = (span(project, str(uuid4())) for _ in range(3))
    first["span_attributes"]["gen_ai.agent.name"] = "a"
    second["span_attributes"]["gen_ai.agent.name"] = "b"
    wrong["span_attributes"].update(
        {"gen_ai.agent.name": "c", "fi.skill.digest": "wrong"}
    )
    seed_ch_spans(
        [first, first, second, wrong, span(foreign, str(uuid4()))],
        client=runtime_ch,
        version_from_created_at=True,
    )
    query = builder(project)
    statement = query.build_filter_values(
        field="skill.agent", verified_identities=identities, limit=1
    )
    assert execute(runtime_ch, statement) == [{"value": "a"}, {"value": "b"}]
    assert execute(
        runtime_ch,
        query.build_filter_values(
            field="skill.agent", verified_identities=identities, after="a", limit=1
        ),
    ) == [{"value": "b"}]
    assert execute(
        runtime_ch,
        query.build_filter_values(field="skill.name", verified_identities=identities),
    ) == [{"value": SKILL}]
    assert execute(
        runtime_ch,
        query.build_filter_values(
            field="skill.version_id", verified_identities=identities
        ),
    ) == [{"value": VERSION}]
    assert (
        execute(
            runtime_ch,
            query.build_filter_values(field="skill.service", verified_identities=[]),
        )
        == []
    )
    seed_ch_spans(
        [{**first, "deleted": True, "created_at": END, "span_attributes": {}}],
        client=runtime_ch,
        version_from_created_at=True,
    )
    assert execute(runtime_ch, statement) == [{"value": "b"}]


@pytest.mark.integration
def test_failed_filter_values_have_no_version_identity(runtime_ch):
    project = str(uuid4())
    failed = span(
        project,
        str(uuid4()),
        status="ERROR",
        span_attributes={
            "fi.skill.name": "unpublished",
            "fi.skill.load.via": "sdk.read_file",
            "error.type": "not_found",
            "gen_ai.agent.name": "worker",
        },
    )
    seed_ch_spans([failed], client=runtime_ch, version_from_created_at=True)
    query = builder(project)
    assert execute(
        runtime_ch,
        query.build_filter_values(
            field="skill.name",
            verified_identities=[],
            failed=True,
        ),
    ) == [{"value": "unpublished"}]
    assert (
        execute(
            runtime_ch,
            query.build_filter_values(
                field="skill.agent",
                verified_identities=[],
                failed=True,
                skill_name="different",
            ),
        )
        == []
    )
    with pytest.raises(ValueError, match="Unsupported"):
        query.build_filter_values(
            field="skill.version_id", verified_identities=[], failed=True
        )


@pytest.mark.integration
def test_real_cohort_counts_roots_whole_trace_cost_and_missing_roots(runtime_ch):
    project = str(uuid4())
    t1, t2, t3 = (str(uuid4()) for _ in range(3))
    first = span(project, t1, latency_ms=5)
    first["span_attributes"].update(
        {"fi.skills.version_ids": [VERSION], "fi.skill.load.cached": True}
    )
    rows = [
        first,
        span(
            project,
            t1,
            name="request",
            parent_span_id="",
            status="ERROR",
            latency_ms=100,
            cost=1,
            total_tokens=2,
            start_time=START - timedelta(minutes=10),
            span_attributes={},
        ),
        span(project, t2, latency_ms=9),
        span(
            project,
            t2,
            name="request",
            parent_span_id="",
            latency_ms=200,
            cost=2,
            total_tokens=20,
            span_attributes={},
        ),
        span(
            project,
            t2,
            name="llm.chat",
            status="ERROR",
            cost=3,
            total_tokens=30,
            span_attributes={"fi.skills.version_ids": [VERSION]},
        ),
        span(project, t3),
    ]
    seed_ch_spans(rows, client=runtime_ch, version_from_created_at=True)
    result = core_metrics(
        execute(
            runtime_ch,
            builder(project).build_cohort_metrics(
                skill_id=SKILL, version_id=VERSION, digest=DIGEST
            ),
        )[0]
    )
    assert result["traces"] == 3 and result["loads"] == 3
    assert result["incomplete"] == 1 and result["failed_requests"] == {
        "count": 1,
        "rate": 0.5,
    }
    assert result["errors_any_span"] == 2
    assert result["latency_ms"]["p95"] == 200
    assert result["cost"]["total"] == pytest.approx(6.3)
    assert result["cost"]["per_trace_mean"] == pytest.approx(2.1)
    assert result["tokens"]["total"] == 55
    assert result["in_scope_cost"]["coverage"] == pytest.approx(2 / 3)
    assert result["in_scope_cost"]["total"] == pytest.approx(3.1)
    assert result["load_overhead_ms_p50"] == 7
    assert result["cached_share"] == pytest.approx(1 / 3)
    assert result["low_sample"] is True


@pytest.mark.integration
def test_real_replay_digest_mismatch_project_collision_and_tombstone(runtime_ch):
    project, foreign = str(uuid4()), str(uuid4())
    trace = str(uuid4())
    good = span(project, trace)
    wrong = span(project, str(uuid4()))
    wrong["span_attributes"]["fi.skill.digest"] = "sha256:wrong"
    seed_ch_spans(
        [good, good, wrong, span(foreign, trace)],
        client=runtime_ch,
        version_from_created_at=True,
    )
    query = builder(project)
    identities = [(SKILL, VERSION, DIGEST)]
    assert execute(
        runtime_ch, query.build_library_counts(verified_identities=identities)
    ) == [{"skill_id": SKILL, "traces": 1}]
    assert execute(
        runtime_ch,
        query.build_mismatch_counts(skill_id=SKILL, verified_identities=identities),
    ) == [{"loads": 1, "traces": 1}]
    seed_ch_spans(
        [
            {
                **good,
                "deleted": True,
                "created_at": START + timedelta(seconds=1),
                "span_attributes": {},
            }
        ],
        client=runtime_ch,
        version_from_created_at=True,
    )
    assert (
        execute(runtime_ch, query.build_library_counts(verified_identities=identities))
        == []
    )


@pytest.mark.integration
def test_denied_via_leaves_usage_failed_and_mismatch_facts(runtime_ch, settings):
    project = str(uuid4())
    rows = {}
    for via in ("host.codex", "sdk.read_file"):
        loaded, mismatch = span(project, str(uuid4())), span(project, str(uuid4()))
        mismatch["span_attributes"]["fi.skill.digest"] = "sha256:wrong"
        for row in (loaded, mismatch):
            row["span_attributes"]["fi.skill.load.via"] = via
        failed = span(
            project,
            str(uuid4()),
            status="ERROR",
            span_attributes={
                "fi.skill.name": "support",
                "fi.skill.load.via": via,
                "error.type": "integrity",
                "gen_ai.agent.name": "worker",
            },
        )
        rows[via] = (loaded, failed, mismatch)
    seed_ch_spans(
        [row for group in rows.values() for row in group],
        client=runtime_ch,
        version_from_created_at=True,
    )
    identities = [(SKILL, VERSION, DIGEST)]

    def facts():
        # Each read compiles anew, as each request does.
        query = builder(project)
        statements = (
            query.build_usage_loads(identities=identities, skill_names=["support"]),
            query.build_usage_loads(
                identities=identities, skill_names=["support"], failed=True
            ),
            query.build_usage_loads(
                identities=identities, skill_names=["support"], mismatch=True
            ),
        )
        cohort = core_metrics(
            execute(
                runtime_ch,
                query.build_cohort_metrics(
                    skill_id=SKILL, version_id=VERSION, digest=DIGEST
                ),
            )[0]
        )
        return [
            {row["span_id"] for row in execute(runtime_ch, statement)}
            for statement in statements
        ] + [cohort["loads"]]

    def expected(*vias):
        return [{rows[via][i]["id"] for via in vias} for i in range(3)] + [len(vias)]

    settings.SKILLS_LOAD_VIA_DENYLIST = {}
    assert facts() == expected("host.codex", "sdk.read_file")
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["host.codex"]}
    assert facts() == expected("sdk.read_file")
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["host.codex", "sdk.read_file"]}
    assert facts() == expected()


CONTEXT = "55555555-5555-4555-8555-555555555555"
CONTEXT_VERSION = "66666666-6666-4666-8666-666666666666"
CONTEXT_DIGEST = "sha256:" + "c" * 64
CONTEXT_STAMP = {
    "fi.context.id": CONTEXT,
    "fi.context.version_id": CONTEXT_VERSION,
    "fi.context.digest": CONTEXT_DIGEST,
}


def context_members(client, project):
    # Each read compiles anew, as each request does.
    return execute(
        client,
        builder(project).build_context_members(
            resource_id=CONTEXT, identities=[(CONTEXT, CONTEXT_VERSION, CONTEXT_DIGEST)]
        ),
    )


def stamped(project, trace, *, via, **changes):
    row = span(project, trace, **changes)
    row["span_attributes"].update({**CONTEXT_STAMP, "fi.skill.load.via": via})
    return row


@pytest.mark.integration
def test_context_members_judge_only_the_winning_skill_load_via(runtime_ch, settings):
    project = str(uuid4())
    # Not a skill.load: its via is never judged, even with skill attributes.
    other = stamped(project, str(uuid4()), via="host.codex", name="llm.chat")
    denied = stamped(project, str(uuid4()), via="host.codex")
    allowed = stamped(project, str(uuid4()), via="sdk.read_file")
    lifted = stamped(project, str(uuid4()), via="host.codex")
    imposed = stamped(project, str(uuid4()), via="sdk.read_file")
    later = START + timedelta(seconds=1)
    revisions = [
        {
            **row,
            "created_at": later,
            "span_attributes": {**row["span_attributes"], "fi.skill.load.via": via},
        }
        for row, via in ((lifted, "sdk.read_file"), (imposed, "host.codex"))
    ]
    seed_ch_spans(
        [other, denied, allowed, lifted, imposed],
        client=runtime_ch,
        version_from_created_at=True,
    )
    # A separate insert, so both revisions stay physical until the read.
    seed_ch_spans(revisions, client=runtime_ch, version_from_created_at=True)

    def members():
        return {row["span_id"] for row in context_members(runtime_ch, project)}

    settings.SKILLS_LOAD_VIA_DENYLIST = {}
    assert members() == {row["id"] for row in (other, denied, allowed, lifted, imposed)}
    # The winning revision's via decides, in either direction.
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["host.codex"]}
    assert members() == {other["id"], allowed["id"], lifted["id"]}


@pytest.mark.integration
def test_denied_load_in_a_context_trace_keeps_the_trace_and_its_cost(
    runtime_ch, settings
):
    project, shared, alone = str(uuid4()), str(uuid4()), str(uuid4())
    context_load = span(
        project,
        shared,
        name="context.load",
        cost=0.5,
        span_attributes=dict(CONTEXT_STAMP),
    )
    load = stamped(project, shared, via="host.codex", cost=2)
    lone = stamped(project, alone, via="host.codex", cost=4)
    seed_ch_spans(
        [context_load, load, lone], client=runtime_ch, version_from_created_at=True
    )

    def cohort():
        members = context_members(runtime_ch, project)
        traces = sorted({(str(row["project_id"]), row["trace_id"]) for row in members})
        spans = execute(runtime_ch, builder(project).build_usage_spans(members=traces))
        return {row["span_id"] for row in members}, sum(row["cost"] for row in spans)

    settings.SKILLS_LOAD_VIA_DENYLIST = {}
    ids, cost = cohort()
    assert ids == {context_load["id"], load["id"], lone["id"]}
    assert cost == pytest.approx(6.5)
    # Intended: membership is per span. The denied load leaves, but its trace
    # stays through the context.load, so the load's cost still counts.
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["host.codex"]}
    ids, cost = cohort()
    assert ids == {context_load["id"]}
    assert cost == pytest.approx(2.5)


@pytest.mark.integration
@pytest.mark.parametrize("had_name", [False, True], ids=["never-named", "name-removed"])
def test_verified_load_without_a_name_hydrates_and_counts_once(runtime_ch, had_name):
    project, trace = str(uuid4()), str(uuid4())
    original = span(project, trace)
    winner = {
        **original,
        "created_at": START + timedelta(seconds=1),
        "span_attributes": dict(original["span_attributes"]),
    }
    del winner["span_attributes"]["fi.skill.name"]
    if had_name:
        seed_ch_spans([original], client=runtime_ch, version_from_created_at=True)
    seed_ch_spans([winner], client=runtime_ch, version_from_created_at=True)
    query = builder(project)
    identities = [(SKILL, VERSION, DIGEST)]

    def assert_visible_once():
        (hydrated,) = execute(runtime_ch, query.build_trace_loads(trace_ids=[trace]))
        assert hydrated["span_id"] == winner["id"]
        (usage,) = execute(
            runtime_ch,
            query.build_usage_loads(identities=identities, skill_names=["support"]),
        )
        assert (usage["span_id"], usage["skill_name"]) == (winner["id"], "")
        assert execute(
            runtime_ch, query.build_library_counts(verified_identities=identities)
        ) == [{"skill_id": SKILL, "traces": 1}]

    assert_visible_once()
    if had_name:
        runtime_ch.command("OPTIMIZE TABLE spans FINAL")
        assert runtime_ch.query(
            "SELECT count() FROM spans WHERE project_id = %(project)s",
            parameters={"project": project},
        ).result_rows == [(1,)]
        assert_visible_once()


@pytest.mark.integration
def test_winning_start_time_can_move_load_into_another_window(runtime_ch):
    project, trace = str(uuid4()), str(uuid4())
    original = span(project, trace)
    later = START + timedelta(days=1)
    moved = {
        **original,
        "start_time": later,
        "end_time": later + timedelta(milliseconds=7),
        "created_at": later,
    }
    query = builder(project).build_trace_loads(trace_ids=[trace])
    seed_ch_spans([original], client=runtime_ch, version_from_created_at=True)
    assert len(execute(runtime_ch, query)) == 1
    seed_ch_spans([moved], client=runtime_ch, version_from_created_at=True)
    assert execute(runtime_ch, query) == []
    newer = SkillRuntimeQueryBuilder(
        project_ids=[project], start=later, end=later + timedelta(hours=1)
    )
    (row,) = execute(runtime_ch, newer.build_trace_loads(trace_ids=[trace]))
    assert row["span_id"] == original["id"]
    assert row["start_time"].replace(tzinfo=UTC) == later


@pytest.mark.integration
def test_library_deduplicates_overlapping_versions_and_window_is_half_open(runtime_ch):
    project, trace = str(uuid4()), str(uuid4())
    other_version = str(uuid4())
    first = span(project, trace)
    other = span(project, trace)
    other["span_attributes"]["fi.skill.version_id"] = other_version
    boundary = span(project, str(uuid4()), start_time=END, created_at=END)
    seed_ch_spans(
        [first, other, boundary], client=runtime_ch, version_from_created_at=True
    )
    assert execute(
        runtime_ch,
        builder(project).build_library_counts(
            verified_identities=[
                (SKILL, VERSION, DIGEST),
                (SKILL, other_version, DIGEST),
            ]
        ),
    ) == [{"skill_id": SKILL, "traces": 1}]


@pytest.mark.integration
def test_empty_cohort_returns_null_rates_not_nan(runtime_ch):
    project = str(uuid4())
    row = core_metrics(
        execute(
            runtime_ch,
            builder(project).build_cohort_metrics(
                skill_id=SKILL, version_id=VERSION, digest=DIGEST
            ),
        )[0]
    )
    assert row["traces"] == row["loads"] == 0
    assert row["failed_requests"] == {"count": 0, "rate": None}
    assert row["latency_ms"] == {"p50": None, "p95": None}
    assert row["cached_share"] is None and row["in_scope_cost"] is None


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["skill", "agent_context"])
def test_latest_load_replays_corrections_and_ignores_stamped_children(runtime_ch, kind):
    project, foreign = str(uuid4()), str(uuid4())
    prefix = "fi.skill" if kind == "skill" else "fi.context"
    name = "skill.load" if kind == "skill" else "context.load"
    attrs = {f"{prefix}.id": SKILL, f"{prefix}.version_id": VERSION}
    load = span(project, str(uuid4()), name=name, span_attributes=attrs)
    newer_child = span(
        project,
        str(uuid4()),
        name="llm.chat",
        span_attributes=attrs,
        start_time=START + timedelta(minutes=1),
    )
    foreign_load = span(
        foreign,
        str(uuid4()),
        name=name,
        span_attributes=attrs,
        start_time=START + timedelta(minutes=2),
    )
    unknown_version = span(
        project,
        str(uuid4()),
        name=name,
        span_attributes={**attrs, f"{prefix}.version_id": str(uuid4())},
        start_time=START + timedelta(minutes=3),
    )
    seed_ch_spans(
        [load, newer_child, foreign_load, unknown_version],
        client=runtime_ch,
        version_from_created_at=True,
    )
    statement = builder(project).build_latest_load(
        resource_id=SKILL, kind=kind, version_ids=[VERSION]
    )
    rows = execute(runtime_ch, statement)
    assert len(rows) == 1 and rows[0]["version_id"] == VERSION
    # clickhouse-connect returns UTC DateTime64 values naive when its server
    # timezone is UTC; compare the instant rather than the driver's tzinfo.
    assert rows[0]["start_time"].replace(tzinfo=UTC) == START
    seed_ch_spans(
        [
            {
                **load,
                "deleted": True,
                "created_at": END + timedelta(seconds=1),
                "span_attributes": {},
            }
        ],
        client=runtime_ch,
        version_from_created_at=True,
    )
    assert execute(runtime_ch, statement) == []


OTHER_SKILL = "44444444-4444-4444-8444-444444444444"
OTHER_VERSION = "55555555-5555-4555-8555-555555555555"
OTHER_DIGEST = "sha256:" + "b" * 64
OLD_VERSION = "66666666-6666-4666-8666-666666666666"
NEW_VERSION = "77777777-7777-4777-8777-777777777777"
THIRD_SKILL = "88888888-8888-4888-8888-888888888888"
THIRD_VERSION = "99999999-9999-4999-8999-999999999999"
THIRD_DIGEST = "sha256:" + "c" * 64
IDENTITY_COLUMNS = {
    "project_id",
    "trace_id",
    "skill_id",
    "skill_version_id",
    "skill_digest",
}


def other_load(project, trace, **changes):
    row = span(project, trace, **changes)
    row["span_attributes"].update(
        {
            "fi.skill.id": OTHER_SKILL,
            "fi.skill.version_id": OTHER_VERSION,
            "fi.skill.digest": OTHER_DIGEST,
            "fi.skill.name": "other",
        }
    )
    return row


def member_key_row(project, trace):
    return {
        "project_id": project,
        "trace_id": trace,
        "id": "span",
        "observation_type": "unknown",
        "service_name": "support",
        "skill_hour": 0,
    }


@pytest.mark.integration
def test_member_loads_return_only_identities_of_live_loads_in_member_traces(
    runtime_ch,
):
    project, foreign = str(uuid4()), str(uuid4())
    trace, outside = str(uuid4()), str(uuid4())
    mine, other = span(project, trace), other_load(project, trace)
    # An identity no live row carries, so electing the deleted revision would
    # surface it in the result.
    tombstoned = other_load(project, trace)
    tombstoned["span_attributes"].update(
        {
            "fi.skill.id": THIRD_SKILL,
            "fi.skill.version_id": THIRD_VERSION,
            "fi.skill.digest": THIRD_DIGEST,
        }
    )
    reversioned = span(project, trace)
    reversioned["span_attributes"]["fi.skill.version_id"] = OLD_VERSION
    seed_ch_spans(
        [
            mine,
            other,
            tombstoned,
            reversioned,
            # Not a member: another trace, and the same trace id in another project.
            other_load(project, outside),
            other_load(foreign, trace),
        ],
        client=runtime_ch,
        version_from_created_at=True,
    )
    later = START + timedelta(seconds=1)
    seed_ch_spans(
        [
            {
                **tombstoned,
                "deleted": True,
                "created_at": later,
                "span_attributes": {},
            },
            {
                **reversioned,
                "created_at": later,
                "span_attributes": {
                    **reversioned["span_attributes"],
                    "fi.skill.version_id": NEW_VERSION,
                },
            },
        ],
        client=runtime_ch,
        version_from_created_at=True,
    )
    rows = execute(
        runtime_ch, builder(project).build_member_loads(members=[(project, trace)])
    )
    # Identity columns only: no span id, name, label, agent or attribute text.
    assert all(set(row) == IDENTITY_COLUMNS for row in rows)
    assert sorted(
        (
            str(row["project_id"]),
            row["trace_id"],
            row["skill_id"],
            row["skill_version_id"],
            row["skill_digest"],
        )
        for row in rows
    ) == sorted(
        [
            (project, trace, SKILL, VERSION, DIGEST),
            (project, trace, OTHER_SKILL, OTHER_VERSION, OTHER_DIGEST),
            # The re-versioned load is judged on its winning revision only.
            (project, trace, SKILL, NEW_VERSION, DIGEST),
        ]
    )


def test_member_loads_read_one_project_per_statement_in_byte_bounded_batches():
    projects = sorted([str(uuid4()), str(uuid4())])
    traces = {
        project: [f"{index:04d}-" + "t" * 200 for index in range(600)]
        for project in projects
    }
    query = SkillRuntimeQueryBuilder(project_ids=projects, start=START, end=END)
    members = [(project, trace) for project in projects for trace in traces[project]]
    sql, pages = query.build_member_loads(members=members)
    calls = []

    def read_keys(key_sql, binds):
        (project,) = binds["project_ids"]
        calls.append((project, binds["member_trace_ids"]))
        return [member_key_row(project, binds["member_trace_ids"][0])]

    statements = list(pages.statements(sql, read_keys))
    assert len(statements) == len(calls) >= 6
    for project in projects:
        batches = [ids for owner, ids in calls if owner == project]
        assert len(batches) >= 3
        # Disjoint batches that together hold every trace of the project, once.
        assert [trace for ids in batches for trace in ids] == traces[project]
        for ids in batches:
            escaped = 2 + sum(4 + 4 + 2 * len(trace.encode()) for trace in ids)
            assert escaped <= 96 * 1024
    for statement_sql, binds in statements:
        assert len(binds["project_ids"]) == 1 and binds["project_ids"][0] in projects
        assert len(binds["skill_replay_keys"]) == 1
        # Values are bound, never rendered into the statement.
        assert "tttt" not in statement_sql
        assert binds["project_ids"][0] not in statement_sql
    assert {binds["project_ids"][0] for _, binds in statements} == set(projects)


@pytest.mark.parametrize("count,rejected", [(3, False), (4, True)])
def test_member_loads_sentinel_rejects_instead_of_truncating(
    monkeypatch, count, rejected
):
    monkeypatch.setattr(skill_runtime, "_MEMBER_LOAD_SENTINEL", 4)
    project, trace = str(uuid4()), str(uuid4())
    sql, pages = builder(project).build_member_loads(members=[(project, trace)])
    assert "LIMIT 4" in sql and pages.sentinel == 4
    reads = []

    class Service:
        supports_per_query_read_settings = True

        def execute_ch_query(self, query, params, **kwargs):
            reads.append(params)
            if "skill_page_limit" in params:
                rows = [member_key_row(project, trace)]
            else:
                rows = [
                    {
                        "project_id": project,
                        "trace_id": trace,
                        "skill_id": SKILL,
                        "skill_version_id": str(uuid4()),
                        "skill_digest": DIGEST,
                    }
                    for _ in range(count)
                ]
            return SimpleNamespace(data=rows, row_count=len(rows))

    session = RuntimeReadSession(Service(), deadline=ReadDeadline.start(60_000))
    # The caller's limit is one below the sentinel: the extra row only signals.
    statement = (sql, pages)
    if rejected:
        with pytest.raises(SkillsHubError) as error:
            read_runtime_statement(session, statement, max_rows=3)
        assert error.value.code == "runtime_read_too_large"
    else:
        assert len(read_runtime_statement(session, statement, max_rows=3)) == 3


def test_member_load_limit_pairs_with_its_sentinel():
    project = str(uuid4())
    sql, pages = builder(project).build_member_loads(members=[(project, "trace")])
    assert skill_runtime._MEMBER_LOAD_SENTINEL == MEMBER_LOAD_LIMIT + 1
    assert pages.sentinel == MEMBER_LOAD_LIMIT + 1
    assert f"LIMIT {MEMBER_LOAD_LIMIT + 1}" in sql
    # The request reader accepts exactly the rows the builder lets through.
    assert runtime_api.MEMBER_LOAD_LIMIT == MEMBER_LOAD_LIMIT


def test_member_loads_refuse_unauthorized_projects_and_empty_cohorts():
    project = str(uuid4())
    query = builder(project)
    with pytest.raises(ValueError):
        query.build_member_loads(members=[(str(uuid4()), "trace")])
    with pytest.raises(ValueError):
        query.build_member_loads(members=[])
    with pytest.raises(ValueError):
        query.build_member_loads(members=[(project, "")])


@pytest.mark.parametrize("trace_id", ["", "t" * (MEMBER_TRACE_ID_MAX_LENGTH + 1)])
def test_attribution_answers_unavailable_for_an_unreadable_trace_id(trace_id):
    row = {
        "project_id": str(uuid4()),
        "trace_id": trace_id,
        "service_name": "svc",
        "agent_name": "agent",
    }
    cohorts = SimpleNamespace(
        old_loads=[row], new_loads=[], common={runtime_api.agent_key(row)}
    )
    # The id check runs before any read, so no facts or session are needed.
    result = runtime_api.multi_skill_attribution(
        before=SimpleNamespace(),
        after=SimpleNamespace(),
        cohorts=cohorts,
        event=None,
        window="1h",
    )
    assert result == {"available": False, "reason": "overflow"}

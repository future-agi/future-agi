"""Core runtime reads; cloud-only Postgres/ClickHouse validation."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.services.skills_hub import runtime_api
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.runtime_usage import (
    ProjectScope,
    read_runtime_statement,
)
from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.trajectdb.query_builders.skill_runtime import (
    MEMBER_TRACE_ID_MAX_LENGTH,
    RuntimeReadSession,
    SkillRuntimeQueryBuilder,
)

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

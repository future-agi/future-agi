"""The source preview counts every match, not only the rows it lists."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.utils import timezone

from model_hub.models.choices import ModelTypes
from tracer.models.project import Project
from tracer.services.dataset_sources import (
    MAX_FAILURE_SCAN,
    MAX_SOURCES,
    DatasetSourceResultSerializer,
    preview_sources,
)


@pytest.fixture
def project(organization, workspace):
    return Project.no_workspace_objects.create(
        name="matching",
        trace_type="observe",
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )


def root_rows(count, sessions=2):
    # Session ids are UUIDs: the failures read filters eval rows by them.
    session_ids = [str(uuid4()) for _ in range(sessions)]
    now = timezone.now()
    return [
        (
            f"root-{index}",
            str(uuid4()),
            session_ids[index % sessions],
            "trace",
            now - timedelta(seconds=index),
        )
        for index in range(count)
    ]


def reader_with(*results):
    reader = MagicMock()
    reader.__enter__.return_value = reader
    reader._client.query.side_effect = [
        SimpleNamespace(result_rows=rows) for rows in results
    ]
    return reader


def run(project, kind, failures_only, reader, **pins):
    with patch("tracer.services.dataset_sources.get_reader", return_value=reader):
        result = preview_sources(
            project, {"source_kind": kind, "failures_only": failures_only, **pins}
        )
    serializer = DatasetSourceResultSerializer(data=result)
    assert serializer.is_valid(), serializer.errors
    return result


@pytest.mark.django_db
@pytest.mark.parametrize("kind, expected", [("sessions", 2), ("traces", 3)])
def test_uncapped_preview_counts_distinct_sessions_or_traces(project, kind, expected):
    reader = reader_with(root_rows(3))
    result = run(project, kind, False, reader)
    assert result["limited"] is False
    assert result["matching"] == expected
    # Nothing is counted twice: the listed rows are the whole match.
    assert reader._client.query.call_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind, unit",
    [
        ("sessions", "uniqExact(trace_session_id)"),
        ("traces", "uniqExact(trace_id)"),
    ],
)
def test_capped_preview_counts_every_match_on_the_same_scope(project, kind, unit):
    reader = reader_with(root_rows(MAX_SOURCES + 1), [(1240,)])
    result = run(project, kind, False, reader)
    assert result["limited"] is True
    assert len(result["items"]) == MAX_SOURCES
    assert result["matching"] == 1240
    listed, counted = reader._client.query.call_args_list
    sql = counted.args[0]
    assert sql.startswith(f"SELECT {unit} FROM spans FINAL WHERE ")
    assert "LIMIT" not in sql
    for predicate in (
        "project_id = %(project)s",
        "org_id = %(org)s",
        "is_deleted = 0",
        "start_time >= %(since)s",
        "parent_span_id = ''",
    ):
        assert predicate in sql
    assert counted.kwargs["parameters"] == listed.kwargs["parameters"]
    assert counted.kwargs["parameters"]["org"] == str(project.organization_id)


def fail(project, trace_id):
    """A failing completed eval result on a trace of ``project``."""
    from tracer.models.observation_span import EvalLogger
    from tracer.models.trace import Trace

    Trace.no_workspace_objects.get_or_create(
        id=trace_id, defaults={"project": project, "name": "failed"}
    )
    EvalLogger.no_workspace_objects.create(
        trace_id=trace_id,
        observation_span_id=f"span-{trace_id}",
        status="completed",
        output_bool=False,
    )


@pytest.mark.django_db
def test_capped_failures_preview_without_failures_counts_none(project):
    # The project-week's failing ids are read first; with none, nothing is
    # listed and the count is an exact zero, not unknown.
    reader = reader_with(root_rows(MAX_SOURCES + 1))
    result = run(project, "sessions", True, reader)
    assert result["limited"] is False
    assert result["items"] == []
    assert result["matching"] == 0
    assert reader._client.query.call_count == 1


@pytest.mark.django_db
def test_capped_failures_preview_lists_and_counts_only_failures(project):
    rows = root_rows(MAX_SOURCES + 1)
    failing = [rows[-1], rows[-2]]
    for row in failing:
        fail(project, row[1])
    reader = reader_with(rows, failing)
    result = run(project, "traces", True, reader)
    assert result["limited"] is False
    assert sorted(item["trace_id"] for item in result["items"]) == sorted(
        row[1] for row in failing
    )
    assert result["matching"] == 2
    listed, refocused = reader._client.query.call_args_list
    assert "trace_id IN %(failed_traces)s" in refocused.args[0]
    assert "LIMIT 201" in refocused.args[0]
    params = refocused.kwargs["parameters"]
    assert params["failed_traces"] == tuple(sorted(row[1] for row in failing))
    assert params["org"] == str(project.organization_id)


@pytest.mark.django_db
def test_capped_failures_over_the_cap_count_on_the_failure_predicate(project):
    rows = root_rows(MAX_SOURCES + 1)
    for row in rows:
        fail(project, row[1])
    reader = reader_with(rows, rows, [(612,)])
    result = run(project, "traces", True, reader)
    assert result["limited"] is True
    assert result["matching"] == 612
    counted = reader._client.query.call_args_list[2]
    assert counted.args[0].startswith("SELECT uniqExact(trace_id) FROM spans FINAL")
    assert "trace_id IN %(failed_traces)s" in counted.args[0]


@pytest.mark.django_db
def test_failure_scan_past_its_bound_leaves_the_count_unknown(project):
    rows = root_rows(MAX_SOURCES + 1)
    fail(project, rows[0][1])
    fail(project, rows[1][1])
    reader = reader_with(rows)
    with patch("tracer.services.dataset_sources.MAX_FAILURE_SCAN", 1):
        result = run(project, "sessions", True, reader)
    assert result["limited"] is True
    assert result["matching"] is None
    assert reader._client.query.call_count == 1


def fail_session(project, session_id):
    """A failing completed session-level eval result of ``project``: no trace
    and no span, the session set (the eval logger's per-target FK rule)."""
    from tracer.models.observation_span import EvalLogger
    from tracer.models.trace_session import TraceSession

    TraceSession.no_workspace_objects.get_or_create(
        id=session_id, defaults={"project": project}
    )
    EvalLogger.no_workspace_objects.create(
        trace_session_id=session_id,
        target_type="session",
        status="completed",
        output_bool=False,
    )


@pytest.mark.django_db
def test_capped_traces_preview_lists_the_traces_of_a_failing_session(project):
    # A session-level failure marks every trace of its session, as the
    # uncapped per-row filter does, so the capped read asks for it too.
    rows = root_rows(MAX_SOURCES + 1)
    session = rows[0][2]
    fail_session(project, session)
    in_session = [row for row in rows if row[2] == session][:3]
    reader = reader_with(rows, in_session)
    result = run(project, "traces", True, reader)
    assert result["limited"] is False
    assert sorted(item["trace_id"] for item in result["items"]) == sorted(
        row[1] for row in in_session
    )
    assert result["matching"] == 3
    listed, refocused = reader._client.query.call_args_list
    assert "trace_session_id IN %(failed_sessions)s" in refocused.args[0]
    assert refocused.kwargs["parameters"]["failed_sessions"] == (session,)


@pytest.mark.django_db
def test_capped_failure_reads_raise_the_query_size_for_their_id_lists(project):
    # Up to MAX_FAILURE_SCAN trace ids and as many session ids reach the query
    # text, about 40 bytes each: past ClickHouse's default 256 KiB.
    rows = root_rows(MAX_SOURCES + 1)
    for row in rows:
        fail(project, row[1])
    reader = reader_with(rows, rows, [(612,)])
    run(project, "sessions", True, reader)
    listed, refocused, counted = reader._client.query.call_args_list
    for call in (refocused, counted):
        assert call.kwargs["settings"]["max_query_size"] >= 2 * MAX_FAILURE_SCAN * 64


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["traces", "sessions"])
def test_a_pinned_failures_preview_never_scans_for_failures(project, kind):
    rows = root_rows(MAX_SOURCES + 1)
    fail(project, rows[-1][1])
    reader = reader_with(rows)
    pins = (
        {"trace_ids": [row[1] for row in rows[:5]]}
        if kind == "traces"
        else {"session_ids": [rows[0][2]]}
    )
    result = run(project, kind, True, reader, **pins)
    assert result["limited"] is True
    assert result["matching"] is None
    assert reader._client.query.call_count == 1


@pytest.mark.django_db
def test_a_capped_spans_failures_preview_never_scans_for_failures(project):
    rows = root_rows(MAX_SOURCES + 1)
    fail(project, rows[-1][1])
    reader = reader_with(rows)
    result = run(project, "spans", True, reader)
    assert result["limited"] is True
    assert result["matching"] is None
    assert reader._client.query.call_count == 1


@pytest.mark.django_db
def test_the_failure_scan_counts_no_other_projects_evaluation(
    project, organization, workspace, eval_template
):
    # A failing result recorded under another project's eval config is that
    # project's evaluation, even on a trace id this project also sent.
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.observation_span import EvalLogger
    from tracer.models.trace import Trace

    other = Project.no_workspace_objects.create(
        name="other",
        trace_type="observe",
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    config = CustomEvalConfig.objects.create(
        name="other eval",
        project=other,
        eval_template=eval_template,
        config={"threshold": 0.8},
        mapping={"input": "input", "output": "output"},
        filters={},
    )
    rows = root_rows(MAX_SOURCES + 1)
    trace_id = rows[-1][1]
    Trace.no_workspace_objects.get_or_create(
        id=trace_id, defaults={"project": project, "name": "shared"}
    )
    EvalLogger.no_workspace_objects.create(
        trace_id=trace_id,
        observation_span_id=f"span-{trace_id}",
        custom_eval_config=config,
        status="completed",
        output_bool=False,
    )
    reader = reader_with(rows)
    result = run(project, "traces", True, reader)
    assert result["items"] == []
    assert result["matching"] == 0
    assert reader._client.query.call_count == 1

"""Heartbeat usage counts read from real ClickHouse and Postgres rows.

Every other telemetry test patches ``collect_counts``. These run it on rows in
an isolated past UTC hour, so a self-hosted heartbeat is known to carry the
trace, span and eval counts of its window: exact numbers when there was
activity, null only when a collector failed, never a silent 0.

The ClickHouse cases write to an owned test database with the repo's v2
schema on the test sidecar (conftest's guarded helpers), so the deployment-wide
counts are exact. They run wherever the sidecar is named, as in backend-ci
(``FI_CH_TEST_SIDECAR_NATIVE_PORT`` / ``FI_CH_TEST_SIDECAR_HTTP_PORT``), and
skip only when no test ClickHouse is named. The Postgres and failure cases
always run.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from structlog.testing import capture_logs

from tfc.deployment_telemetry import ch_counts
from tfc.deployment_telemetry.collectors import collect_counts

TRACE_A = "a7420000-0000-4000-8000-00000000000a"
TRACE_B = "b7420000-0000-4000-8000-00000000000b"
TRACE_OUTSIDE = "c7420000-0000-4000-8000-00000000000c"
# Its only span's newest version is a tombstone, in a project of its own.
TRACE_GONE = "d7420000-0000-4000-8000-00000000000d"

EVAL_LOGGERS = 2
MODEL_HUB_EVALUATIONS = 3
DATASET_EVAL_RUNS = 4


def _isolated_window() -> tuple[datetime, datetime]:
    """A whole past UTC hour 30-300 days back, different on each run."""
    hours_back = 30 * 24 + uuid.uuid4().int % (270 * 24)
    start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start -= timedelta(hours=hours_back)
    return start, start + timedelta(hours=1)


def _ch_text(moment: datetime) -> str:
    """A DateTime64(6, 'UTC') literal, independent of the client's timezone."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


@pytest.fixture
def fresh_ch_client():
    """The counts client is a module singleton; never let one leak across tests."""
    ch_counts._ch25_client = None
    yield
    ch_counts._ch25_client = None


def _seed_spans(insert, window_start, window_end):
    """2 traces with 3 live spans in the window, plus rows that must not count."""
    t = window_start + timedelta(minutes=10)
    insert(trace_id=TRACE_A, span_id="a-root", start=t, version=10)
    # Exactly at the window start: counted.
    insert(trace_id=TRACE_A, span_id="a-child", start=window_start, version=10)
    # Written twice: one span after FINAL.
    insert(trace_id=TRACE_B, span_id="b-root", start=t, version=10)
    insert(trace_id=TRACE_B, span_id="b-root", start=t, version=20)
    # Its newest version is a tombstone: not counted.
    insert(trace_id=TRACE_B, span_id="b-gone", start=t, version=10)
    insert(trace_id=TRACE_B, span_id="b-gone", start=t, version=20, deleted=1)
    # A trace whose only span's newest version is a tombstone: neither the
    # trace nor its project counts.
    gone_project = uuid.uuid4()
    insert(
        trace_id=TRACE_GONE, span_id="d-only", start=t, version=10, project=gone_project
    )
    insert(
        trace_id=TRACE_GONE,
        span_id="d-only",
        start=t,
        version=20,
        deleted=1,
        project=gone_project,
    )
    # Outside the half-open window [start, end).
    insert(trace_id=TRACE_OUTSIDE, span_id="at-end", start=window_end, version=10)
    insert(
        trace_id=TRACE_OUTSIDE,
        span_id="before-start",
        start=window_start - timedelta(microseconds=1),
        version=10,
    )


def _seed_evaluations(organization, workspace, user, window_start, window_end):
    """N EvalLoggers, M model_hub Evaluations and K evaluation Cells in the
    window, plus one of each outside it and a non-evaluation cell inside it."""
    from model_hub.models.ai_model import AIModel
    from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.models.evals_metric import EvalTemplate
    from model_hub.models.evaluation import Evaluation
    from tracer.models.observation_span import EvalLogger, EvalTargetType
    from tracer.models.project import Project
    from tracer.models.trace_session import TraceSession

    inside = window_start + timedelta(minutes=20)
    outside = window_start - timedelta(hours=2)

    def place(queryset, moment, *fields):
        # auto_now_add / auto_now ignore constructor values.
        queryset.update(**dict.fromkeys(fields, moment))

    project = Project.no_workspace_objects.create(
        name=f"th7420-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type=AIModel.ModelTypes.NUMERIC,
    )
    session = TraceSession.no_workspace_objects.create(project=project)
    loggers = [
        EvalLogger.no_workspace_objects.create(
            target_type=EvalTargetType.SESSION, trace_session=session
        )
        for _ in range(EVAL_LOGGERS + 2)
    ]
    # One inside, one just before the window end (counted), one outside and
    # one exactly at the window end (not counted: the window is half-open).
    for logger, moment in zip(
        loggers,
        (inside, window_end - timedelta(microseconds=1), outside, window_end),
        strict=True,
    ):
        place(
            EvalLogger.no_workspace_objects.filter(id=logger.id),
            moment,
            "created_at",
            "updated_at",
        )

    template = EvalTemplate.no_workspace_objects.create(
        name=f"th7420-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail", "eval_type_id": "DeterministicEvaluator"},
    )
    evaluations = [
        Evaluation.no_workspace_objects.create(
            user=user,
            organization=organization,
            workspace=workspace,
            eval_template=template,
        )
        for _ in range(MODEL_HUB_EVALUATIONS + 1)
    ]
    place(
        Evaluation.no_workspace_objects.filter(id__in=[e.id for e in evaluations[:-1]]),
        inside,
        "created_at",
        "updated_at",
    )
    place(
        Evaluation.no_workspace_objects.filter(id=evaluations[-1].id),
        outside,
        "created_at",
        "updated_at",
    )

    dataset = Dataset.no_workspace_objects.create(
        name=f"th7420-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    eval_column = Column.no_workspace_objects.create(
        name="Eval",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
    )
    other_column = Column.no_workspace_objects.create(
        name="Output",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    eval_cells: list[uuid.UUID] = []
    outside_cells: list[uuid.UUID] = []
    other_cells: list[uuid.UUID] = []
    for order in range(DATASET_EVAL_RUNS + 1):
        row = Row.no_workspace_objects.create(dataset=dataset, order=order)
        cell = Cell.no_workspace_objects.create(
            dataset=dataset, column=eval_column, row=row, value="Passed"
        )
        (eval_cells if order < DATASET_EVAL_RUNS else outside_cells).append(cell.id)
        other_cells.append(
            Cell.no_workspace_objects.create(
                dataset=dataset, column=other_column, row=row, value="text"
            ).id
        )
    place(
        Cell.no_workspace_objects.filter(id__in=eval_cells + other_cells),
        inside,
        "created_at",
        "updated_at",
    )
    place(
        Cell.no_workspace_objects.filter(id__in=outside_cells),
        outside,
        "created_at",
        "updated_at",
    )


def _assert_eval_counts(counts):
    assert counts["eval_logger_count"] == EVAL_LOGGERS
    assert counts["model_hub_evaluations_count"] == MODEL_HUB_EVALUATIONS
    assert counts["dataset_eval_runs_count"] == DATASET_EVAL_RUNS
    assert counts["total_evaluations_count"] == (
        EVAL_LOGGERS + MODEL_HUB_EVALUATIONS + DATASET_EVAL_RUNS
    )


@pytest.mark.parametrize(
    "bounds",
    [
        (datetime(2026, 1, 1, 12), datetime(2026, 1, 1, 13, tzinfo=UTC)),
        (datetime(2026, 1, 1, 12, tzinfo=UTC), datetime(2026, 1, 1, 13)),
    ],
)
def test_count_window_must_be_timezone_aware(bounds, fresh_ch_client, monkeypatch):
    """A naive bound is refused before any read, never read as local time."""

    class _Unreachable:
        def execute_read(self, *args, **kwargs):
            raise AssertionError("no read for a naive window")

    monkeypatch.setattr(ch_counts, "_ch25_client", _Unreachable())
    for count in (
        ch_counts.count_spans,
        ch_counts.count_traces,
        ch_counts.ingesting_project_ids,
    ):
        with pytest.raises(ValueError, match="timezone-aware"):
            count(*bounds)


@pytest.mark.django_db
def test_heartbeat_eval_counts_from_postgres(
    organization, workspace, user, fresh_ch_client, monkeypatch
):
    """The Postgres eval counts of the window, exact, with ClickHouse stubbed."""
    window_start, window_end = _isolated_window()
    _seed_evaluations(organization, workspace, user, window_start, window_end)
    monkeypatch.setattr(
        "tfc.deployment_telemetry.collectors.count_traces", lambda *_: 0
    )
    monkeypatch.setattr("tfc.deployment_telemetry.collectors.count_spans", lambda *_: 0)
    monkeypatch.setattr(
        "tfc.deployment_telemetry.collectors.ingesting_project_ids", lambda *_: []
    )

    counts = collect_counts(window_start, window_end)

    _assert_eval_counts(counts)
    assert all(value is not None for value in counts.values()), counts


@pytest.mark.django_db
def test_heartbeat_reports_null_not_zero_when_clickhouse_fails(
    organization, workspace, user, fresh_ch_client, monkeypatch
):
    window_start, window_end = _isolated_window()
    _seed_evaluations(organization, workspace, user, window_start, window_end)

    class _Down:
        def execute_read(self, *args, **kwargs):
            raise ConnectionError("ClickHouse unreachable")

    monkeypatch.setattr(ch_counts, "_ch25_client", _Down())

    with capture_logs() as logs:
        counts = collect_counts(window_start, window_end)

    assert counts["traces_count"] is None
    assert counts["spans_count"] is None
    # Postgres counts are unaffected.
    _assert_eval_counts(counts)
    failed = {
        e["collector"]
        for e in logs
        if e["event"] == "deployment_telemetry_collector_failed"
        and e["log_level"] == "warning"
    }
    assert {"traces", "spans", "active_users"} <= failed


@pytest.mark.django_db
def test_heartbeat_schedule_time_limit_covers_a_slow_cycle(
    fresh_ch_client, monkeypatch
):
    """Every ClickHouse read, and both POSTs, may use their whole timeouts."""
    from tfc.deployment_telemetry import transport
    from tfc.deployment_telemetry.config import get_telemetry_timeout_seconds
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tfc.temporal.schedules.deployment_telemetry import (
        DEPLOYMENT_TELEMETRY_SCHEDULES,
    )

    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_TIMEOUT_SECONDS", raising=False)
    read_seconds: list[float] = []

    class _Slow:
        def execute_read(self, query, params, timeout_ms):
            read_seconds.append(timeout_ms / 1000)
            raise TimeoutError("the read used its whole timeout")

    monkeypatch.setattr(ch_counts, "_ch25_client", _Slow())
    collect_counts(*_isolated_window())

    # Traces, spans and the projects behind active users.
    assert len(read_seconds) == 3
    post_seconds = transport._MAX_ATTEMPTS * get_telemetry_timeout_seconds() + sum(
        transport._RETRY_DELAYS_SECONDS
    )
    # A cycle can register the install and then send its heartbeat.
    schedule = DEPLOYMENT_TELEMETRY_SCHEDULES[0]
    assert schedule.schedule_id == "deployment-telemetry-heartbeat"
    time_limit = _ACTIVITY_REGISTRY[schedule.activity_name]["time_limit"]
    assert time_limit > sum(read_seconds) + 2 * post_seconds

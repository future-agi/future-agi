"""The Trends tab cuts its day and hour buckets in the viewer's time zone."""

import uuid
from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from rest_framework import status

from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.models.trace_error_analysis import ErrorClusterTraces
from tracer.models.trace_investigation import (
    TraceInvestigationGroupingStatus,
    TraceInvestigationReport,
    TraceInvestigationSource,
)
from tracer.tests.test_error_analysis import make_feed_group
from tracer.utils import feed as feed_service

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
# Tuesday 2026-12-22, 03:30 and 20:00 UTC, one member trace each.
OCCURRENCES = (
    datetime(2026, 12, 22, 3, 30, tzinfo=UTC),
    datetime(2026, 12, 22, 20, 0, tzinfo=UTC),
)
TRACE_IDS = (str(uuid.uuid4()), str(uuid.uuid4()))
# One score per occurrence: one UTC day averages them, two local days do not.
SCORES = (0.2, 0.8)


@pytest.fixture(autouse=True)
def _error_feed_entitled(monkeypatch):
    """error_feed is EE-gated; these tests cover the API, not the license."""
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


class _Reader:
    """``get_reader()`` stand-in: each trace has ``users`` as its end users."""

    def __init__(self, users=()):
        self.users = set(users)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def distinct_end_users_by_trace_ids(self, trace_ids, *args, **kwargs):
        if not self.users:
            return {}
        return {str(t): set(self.users) for t in trace_ids}


@pytest.fixture
def cluster(project):
    cluster = make_feed_group(project, "TZ-TRENDS-1")
    for trace_id, created_at in zip(TRACE_IDS, OCCURRENCES, strict=True):
        row = ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
        ErrorClusterTraces.objects.filter(pk=row.pk).update(created_at=created_at)
    return cluster


@pytest.fixture
def scored_cluster(cluster, organization, workspace):
    """Adds a span eval on each member and a passing report at each
    occurrence time."""
    project = cluster.project
    template = EvalTemplate.objects.create(
        name=f"TZ template {uuid.uuid4().hex[:8]}",
        description="Scores the agent reply",
        organization=organization,
        workspace=workspace,
        config={"type": "pass_fail", "criteria": "Follows the refund policy"},
    )
    config = CustomEvalConfig.objects.create(
        name="TZ Eval",
        project=project,
        eval_template=template,
        config={"threshold": 0.5},
        mapping={"input": "input", "output": "output"},
        filters={},
    )
    for trace_id, at, score in zip(TRACE_IDS, OCCURRENCES, SCORES, strict=True):
        row = EvalLogger.objects.create(
            trace_id=trace_id,
            observation_span_id=f"span-{uuid.uuid4().hex[:12]}",
            custom_eval_config=config,
            target_type=EvalTargetType.SPAN,
            output_float=score,
            eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
        )
        EvalLogger.objects.filter(pk=row.pk).update(created_at=at)
        TraceInvestigationReport.objects.create(
            organization=project.organization,
            workspace=project.workspace,
            project=project,
            source=TraceInvestigationSource.LEGACY_SCAN,
            source_record_id=uuid.uuid4(),
            trace_id=uuid.uuid4(),
            recorded_at=at,
            is_current=True,
            has_issues=False,
            execution_status="completed",
            grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
        )
    return cluster


def _trends(cluster, reader=None, **kwargs):
    with (
        patch("django.utils.timezone.now", return_value=NOW),
        patch("tracer.queries.feed.get_reader", return_value=reader or _Reader()),
        patch("tracer.queries.feed._users_affected_in_window", return_value=0),
    ):
        return feed_service.get_trends_tab(
            cluster.cluster_id, [str(cluster.project_id)], days=30, **kwargs
        )


def _cells(result):
    return {
        (cell.day, cell.hour): cell.value
        for row in result.activity_heatmap
        for cell in row
        if cell.value
    }


def _by_day(result, name):
    return {point.date: getattr(point, name) for point in result.events_over_time}


LOS_ANGELES = {"tz": ZoneInfo("America/Los_Angeles")}
KOLKATA = {"tz": ZoneInfo("Asia/Kolkata")}

# day: 0=Sun … 6=Sat
CASES = [
    pytest.param(
        LOS_ANGELES,
        "America/Los_Angeles",
        {(1, 19): 1, (2, 12): 1},
        {"2026-12-21": 1, "2026-12-22": 1},
        id="los-angeles",
    ),
    pytest.param(
        KOLKATA,
        "Asia/Kolkata",
        {(2, 9): 1, (3, 1): 1},
        {"2026-12-22": 1, "2026-12-23": 1},
        id="kolkata",
    ),
    pytest.param(
        {},
        "UTC",
        {(2, 3): 1, (2, 20): 1},
        {"2026-12-22": 2},
        id="no-zone-is-utc",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize("kwargs,time_zone,cells,errors_by_day", CASES)
def test_buckets_follow_the_viewer_zone(
    cluster, kwargs, time_zone, cells, errors_by_day
):
    result = _trends(cluster, **kwargs)

    assert result.time_zone == time_zone
    assert _cells(result) == cells
    assert _by_day(result, "errors") == errors_by_day


@pytest.mark.django_db
@pytest.mark.parametrize("kwargs", [LOS_ANGELES, KOLKATA, {}])
def test_heatmap_and_daily_series_count_the_same_errors(cluster, kwargs):
    result = _trends(cluster, **kwargs)

    heatmap_total = sum(cell.value for row in result.activity_heatmap for cell in row)
    series_total = sum(point.errors for point in result.events_over_time)
    assert heatmap_total == series_total == len(OCCURRENCES)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kwargs,days,sparkline",
    [
        pytest.param(
            LOS_ANGELES, ["2026-12-21", "2026-12-22"], list(SCORES), id="los-angeles"
        ),
        pytest.param(KOLKATA, ["2026-12-22", "2026-12-23"], list(SCORES), id="kolkata"),
        pytest.param({}, ["2026-12-22"], [0.5], id="no-zone-is-utc"),
    ],
)
def test_passing_users_and_scores_follow_the_viewer_zone(
    scored_cluster, kwargs, days, sparkline
):
    result = _trends(scored_cluster, reader=_Reader({"user-1"}), **kwargs)

    per_day = 2 // len(days)
    assert _by_day(result, "errors") == dict.fromkeys(days, per_day)
    assert _by_day(result, "passing") == dict.fromkeys(days, per_day)
    assert _by_day(result, "users") == dict.fromkeys(days, 1)
    [trend] = result.score_trends
    assert trend.sparkline == pytest.approx(sparkline)


@pytest.mark.django_db
class TestTrendsTimeZoneParam:
    def _url(self, cluster):
        return f"/tracer/feed/issues/{cluster.cluster_id}/trends/"

    def test_unknown_zone_is_refused(self, auth_client, project):
        cluster = make_feed_group(project, "TZ-TRENDS-API")

        response = auth_client.get(self._url(cluster), {"tz": "Not/AZone"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Unknown time zone" in response.content.decode()

    def test_legacy_zone_is_answered_by_its_current_name(self, auth_client, project):
        cluster = make_feed_group(project, "TZ-TRENDS-API")

        response = auth_client.get(self._url(cluster), {"tz": "Asia/Calcutta"})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["time_zone"] == "Asia/Kolkata"

    def test_no_zone_is_utc(self, auth_client, project):
        cluster = make_feed_group(project, "TZ-TRENDS-API")

        response = auth_client.get(self._url(cluster))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["time_zone"] == "UTC"

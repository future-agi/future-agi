"""Regression tests for feed list column projection and stats query count."""

import importlib.util
import sys
import types
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest


def _load_feed_module():
    """Import tracer.queries.feed, stubbing heavy deps when Django is unconfigured."""
    try:
        from django.conf import settings

        if settings.configured:
            from tracer.queries import feed

            return feed
    except Exception:
        pass

    repo_root = Path(__file__).resolve().parents[2]
    feed_path = repo_root / "tracer" / "queries" / "feed.py"

    class _FakeField:
        def __init__(self, name=""):
            self.name = name

        def __eq__(self, other):
            return self

        def __ne__(self, other):
            return self

    class _FakeModel:
        objects = None

    class _FakeFeedIssueStatus:
        ESCALATING = "escalating"
        FOR_REVIEW = "for_review"
        REOPENED = "reopened"
        ACKNOWLEDGED = "acknowledged"
        RESOLVED = "resolved"

    def _dc_factory(name):
        return type(
            name,
            (),
            {"__init__": lambda self, **kw: self.__dict__.update(kw)},
        )

    stubs: dict[str, types.ModuleType] = {}

    def _ensure_pkg(name: str) -> types.ModuleType:
        if name in stubs:
            return stubs[name]
        mod = types.ModuleType(name)
        mod.__path__ = []  # type: ignore[attr-defined]
        stubs[name] = mod
        return mod

    for pkg in (
        "numpy",
        "structlog",
        "django",
        "django.conf",
        "django.contrib",
        "django.contrib.auth",
        "django.core",
        "django.core.cache",
        "django.db",
        "django.db.models",
        "django.db.models.functions",
        "django.utils",
        "tracer",
        "tracer.models",
        "tracer.models.observation_span",
        "tracer.models.trace_error_analysis",
        "tracer.models.trace_grouping",
        "tracer.models.trace_investigation",
        "tracer.queries",
        "tracer.services",
        "tracer.services.clickhouse",
        "tracer.services.clickhouse.v2",
        "tracer.services.clickhouse.v2.span_reader",
        "tracer.services.clickhouse.v2.trajectory_hydration",
        "tracer.services.feed_recording_gate",
        "tracer.services.grouping",
        "tracer.services.grouping.human_edits",
        "tracer.services.simulation_recordings",
        "tracer.types",
        "tracer.types.feed_types",
    ):
        _ensure_pkg(pkg)

    stubs["structlog"].get_logger = lambda *a, **kw: None
    stubs["django.conf"].settings = types.SimpleNamespace(
        configured=False, INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS=5000
    )
    stubs["django.contrib.auth"].get_user_model = lambda: _FakeModel
    stubs["django.core.cache"].cache = None
    stubs["django.db"].transaction = None
    for attr in (
        "Avg",
        "Case",
        "Count",
        "DateTimeField",
        "F",
        "FloatField",
        "IntegerField",
        "Max",
        "Q",
        "QuerySet",
        "Value",
        "When",
    ):
        setattr(stubs["django.db.models"], attr, lambda *a, **kw: None)
    stubs["django.db.models.functions"].Coalesce = lambda *a, **kw: None
    stubs["django.db.models.functions"].Left = lambda *a, **kw: ("Left", a)
    stubs["django.db.models.functions"].TruncDate = lambda *a, **kw: None
    stubs["django.utils"].timezone = types.SimpleNamespace(
        now=lambda: datetime.now(UTC)
    )

    stubs["tracer.models.observation_span"].EvalLogger = _FakeModel
    stubs["tracer.models.observation_span"].EvalTargetType = types.SimpleNamespace(
        SPAN="span", TRACE="trace", SESSION="session"
    )
    stubs["tracer.models.trace_error_analysis"].ClusterSource = _FakeModel
    stubs["tracer.models.trace_error_analysis"].FeedIssueStatus = _FakeFeedIssueStatus
    stubs["tracer.models.trace_error_analysis"].TraceErrorAnalysis = _FakeModel
    stubs["tracer.models.trace_error_analysis"].TraceErrorDetail = _FakeModel
    stubs["tracer.models.trace_error_analysis"].TraceErrorGroup = _FakeModel
    stubs["tracer.models.trace_grouping"].TraceGroupingIssueState = _FakeModel
    for attr in (
        "TraceInvestigationAttributionEvidence",
        "TraceInvestigationFinding",
        "TraceInvestigationFindingEvidence",
        "TraceInvestigationKeyMoment",
        "TraceInvestigationReport",
        "TraceInvestigationSource",
        "TraceInvestigationTool",
    ):
        setattr(stubs["tracer.models.trace_investigation"], attr, _FakeModel)
    stubs["tracer.queries"].deep_analysis_state = None
    stubs["tracer.services.clickhouse.v2"].get_reader = None
    stubs["tracer.services.clickhouse.v2.span_reader"].CHSpan = object
    stubs["tracer.services.clickhouse.v2.span_reader"].merge_span_attributes = None
    stubs[
        "tracer.services.clickhouse.v2.trajectory_hydration"
    ].CONTENT_UNAVAILABLE_KEY = ""
    stubs[
        "tracer.services.clickhouse.v2.trajectory_hydration"
    ].CSV_UNAVAILABLE_PREFIX = ""
    stubs["tracer.services.clickhouse.v2.trajectory_hydration"].unavailable_sides = None
    for attr in (
        "TraceEvidenceUnavailable",
        "traces_require_strict",
        "withheld_trace_keys",
    ):
        setattr(stubs["tracer.services.feed_recording_gate"], attr, None)
    import re

    stubs["tracer.services.feed_recording_gate"].strict_text = lambda text: (
        re.sub(r"https?://\S+", "", text) if isinstance(text, str) else None
    )
    for attr in (
        "GroupingHumanEditUnavailable",
        "edit_grouping_issue",
        "is_grouping_issue",
    ):
        setattr(stubs["tracer.services.grouping.human_edits"], attr, None)
    stubs["tracer.services.simulation_recordings"].trace_evidence_key = None

    for cls_name in (
        "CoOccurringIssue",
        "DeepAnalysisDispatchResponse",
        "DeepAnalysisResponse",
        "ErrorName",
        "EvaluationResult",
        "EventsOverTimePoint",
        "FeedDetailCore",
        "FeedEscalation",
        "FeedListResponse",
        "FeedListRow",
        "FeedSidebar",
        "FeedStats",
        "FeedUpdatePayload",
        "HeatmapCell",
        "KeyMoment",
        "OverviewResponse",
        "PatternInsight",
        "PatternSummary",
        "RcaSummary",
        "Recommendation",
        "RepresentativeTrace",
        "RootCause",
        "ScoreTrend",
        "SidebarAIMetadata",
        "SidebarTimeline",
        "TraceEvidence",
        "TracePreview",
        "TracesAggregates",
        "TracesListRow",
        "TracesTabResponse",
        "TraceSummary",
        "TrendMetric",
        "TrendPoint",
        "TrendsTabResponse",
    ):
        setattr(stubs["tracer.types.feed_types"], cls_name, _dc_factory(cls_name))

    saved = {k: sys.modules.get(k) for k in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location(
            "_isolated_tracer_queries_feed", feed_path
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for k, prev in saved.items():
            if prev is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev


@dataclass
class _FakeUser:
    id: str
    email: str


@dataclass
class _FakeProject:
    id: str
    name: str


@dataclass
class _FakeCluster:
    pk: str
    cluster_id: str
    source: str
    title: str
    issue_category: str
    issue_group: str
    status: str
    status_origin: str
    status_revision: int
    status_changed_at: datetime | None
    escalation_state: dict
    priority: str
    severity_assessment_status: str
    severity_source: str
    severity_reason: str
    error_count: int
    unique_traces: int
    fix_layer: str | None
    first_seen: datetime | None
    last_seen: datetime | None
    project_id: str
    project: _FakeProject
    assignee_id: str | None
    assignee: _FakeUser | None
    external_issue_url: str | None
    external_issue_id: str | None
    rca_preview_head: str | None = None


class _FakeListQuerySet:
    def __init__(self, rows):
        self._rows = rows
        self.only_fields: tuple[str, ...] | None = None
        self.annotations: dict = {}

    def order_by(self, *args):
        return self

    def count(self):
        return len(self._rows)

    def only(self, *fields):
        self.only_fields = fields
        return self

    def annotate(self, **kwargs):
        self.annotations.update(kwargs)
        return self

    def __getitem__(self, item):
        if isinstance(item, slice):
            return self._rows[item]
        return self._rows[item]


class _FakeStatsQuerySet:
    def __init__(self, status_rows, pks):
        self._status_rows = status_rows
        self._pks = pks
        self.aggregate_called = False

    def filter(self, **kwargs):
        return self

    def values(self, *fields):
        return self

    def annotate(self, **kwargs):
        return self._status_rows

    def aggregate(self, **kwargs):
        self.aggregate_called = True
        raise AssertionError(
            "get_stats should not run a separate aggregate COUNT query"
        )

    def values_list(self, *fields, flat=False):
        return self._pks


def _sample_cluster(pk: str, project_id: str) -> _FakeCluster:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return _FakeCluster(
        pk=pk,
        cluster_id=f"FEED-{pk}",
        source="scanner",
        title="Sample issue",
        issue_category="Tool Failures",
        issue_group="Tool Failures",
        status="for_review",
        status_origin="system",
        status_revision=1,
        status_changed_at=now,
        escalation_state={},
        priority="high",
        severity_assessment_status="assessed",
        severity_source="llm",
        severity_reason="reason",
        error_count=5,
        unique_traces=3,
        fix_layer="Tools",
        first_seen=now,
        last_seen=now,
        project_id=project_id,
        project=_FakeProject(id=project_id, name="Proj"),
        assignee_id="u1",
        assignee=_FakeUser(id="u1", email="a@example.com"),
        external_issue_url=None,
        external_issue_id=None,
    )


def test_list_clusters_projects_only_required_fields():
    feed = _load_feed_module()
    qs = _FakeListQuerySet([_sample_cluster("c1", "p1")])
    with (
        patch.object(feed, "_base_qs", return_value=qs),
        patch.object(feed, "_apply_filters", return_value=qs),
        patch.object(feed, "_fetch_trends_batch", return_value={}),
        patch.object(feed, "_user_and_session_counts", return_value=({}, {})),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
        patch.object(feed, "voice_project_ids", return_value=set()),
    ):
        resp = feed.list_clusters(["p1"])

    assert len(resp.data) == 1
    assert qs.only_fields is not None
    assert set(qs.only_fields) == set(feed._LIST_CLUSTER_FIELDS)
    for heavy_col in (
        "rca_trace",
        "rca_synthesis",
        "rca_fix",
        "rca_evidence_trace_ids",
        "combined_description",
        "trace_impact",
        "error_ids",
    ):
        assert heavy_col not in qs.only_fields
    assert "rca_preview_head" in qs.annotations


def test_list_clusters_builds_sanitized_root_cause_preview():
    feed = _load_feed_module()
    with_rca = _sample_cluster("c1", "p1")
    with_rca.rca_preview_head = "Upstream times out.\n See https://x.example/a"
    url_only = _sample_cluster("c2", "p1")
    url_only.rca_preview_head = "https://x.example/only"
    empty = _sample_cluster("c3", "p1")
    empty.rca_preview_head = ""

    qs = _FakeListQuerySet([with_rca, url_only, empty])
    with (
        patch.object(feed, "_base_qs", return_value=qs),
        patch.object(feed, "_apply_filters", return_value=qs),
        patch.object(feed, "_fetch_trends_batch", return_value={}),
        patch.object(feed, "_user_and_session_counts", return_value=({}, {})),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
        patch.object(feed, "voice_project_ids", return_value=set()),
    ):
        resp = feed.list_clusters(["p1"])

    assert resp.data[0].root_cause_preview == "Upstream times out. See"
    assert resp.data[1].root_cause_preview is None
    assert resp.data[2].root_cause_preview is None


def test_list_clusters_deduplicates_voice_project_ids():
    feed = _load_feed_module()
    qs = _FakeListQuerySet(
        [
            _sample_cluster("c1", "p1"),
            _sample_cluster("c2", "p1"),
            _sample_cluster("c3", "p2"),
        ]
    )
    seen_pids: list[list[str]] = []

    def _capture_voice(pids):
        seen_pids.append(pids)
        return set()

    with (
        patch.object(feed, "_base_qs", return_value=qs),
        patch.object(feed, "_apply_filters", return_value=qs),
        patch.object(feed, "_fetch_trends_batch", return_value={}),
        patch.object(feed, "_user_and_session_counts", return_value=({}, {})),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
        patch.object(feed, "voice_project_ids", side_effect=_capture_voice),
    ):
        feed.list_clusters(["p1", "p2"])

    assert seen_pids == [["p1", "p2"]]


def test_get_stats_derives_total_without_redundant_aggregate_query():
    feed = _load_feed_module()
    qs = _FakeStatsQuerySet(
        status_rows=[
            {"status": "for_review", "n": 4},
            {"status": "escalating", "n": 2},
            {"status": "resolved", "n": 1},
        ],
        pks=["c1", "c2"],
    )
    with (
        patch.object(feed, "_base_qs", return_value=qs),
        patch.object(
            feed, "_cluster_member_keys", return_value=[("t1", None, "c1", "p1")]
        ),
        patch.object(
            feed, "_fetch_users_affected_batch", return_value={"c1": 3, "c2": 2}
        ),
    ):
        stats = feed.get_stats(["p1"])

    assert not qs.aggregate_called
    assert stats.total_errors == 7
    assert stats.for_review == 4
    assert stats.escalating == 2
    assert stats.resolved == 1
    assert stats.affected_users == 5


def test_get_stats_skips_member_lookup_when_no_clusters():
    feed = _load_feed_module()
    qs = _FakeStatsQuerySet(status_rows=[], pks=[])
    with (
        patch.object(feed, "_base_qs", return_value=qs),
        patch.object(feed, "_cluster_member_keys") as member_keys,
    ):
        stats = feed.get_stats(["p1"])

    assert stats.total_errors == 0
    assert stats.affected_users == 0
    member_keys.assert_not_called()


@pytest.mark.django_db
def test_get_stats_window_matches_list_for_same_time_range(project):
    """Status-tab counts and the list total must agree for one time window."""
    from django.utils import timezone

    from tracer.models.trace_error_analysis import (
        ClusterSource,
        FeedIssueStatus,
        TraceErrorGroup,
    )
    from tracer.queries import feed

    now = timezone.now()
    seeds = [
        ("K-WIN-1", FeedIssueStatus.ESCALATING, now - timedelta(days=1)),
        ("K-WIN-2", FeedIssueStatus.FOR_REVIEW, now - timedelta(days=2)),
        ("K-WIN-3", FeedIssueStatus.FOR_REVIEW, now - timedelta(days=3)),
        ("K-WIN-4", FeedIssueStatus.RESOLVED, now - timedelta(days=5)),
        ("K-OLD-1", FeedIssueStatus.FOR_REVIEW, now - timedelta(days=30)),
        ("K-OLD-2", FeedIssueStatus.ACKNOWLEDGED, now - timedelta(days=30)),
    ]
    for cluster_id, status, last_seen in seeds:
        TraceErrorGroup.objects.create(
            project=project,
            cluster_id=cluster_id,
            error_type="window-error",
            source=ClusterSource.SCANNER,
            issue_group="Tool Failures",
            title=cluster_id,
            status=status,
            first_seen=last_seen,
            last_seen=last_seen,
        )
    pids = [str(project.id)]
    days = 7

    stats = feed.get_stats(pids, time_range_days=days)
    listed = feed.list_clusters(pids, time_range_days=days, limit=100)

    assert stats.total_errors == listed.total == 4
    assert {row.cluster_id for row in listed.data} == {
        "K-WIN-1",
        "K-WIN-2",
        "K-WIN-3",
        "K-WIN-4",
    }
    for status in FeedIssueStatus:
        by_status = feed.list_clusters(pids, status=status, time_range_days=days)
        assert getattr(stats, status.value) == by_status.total, status
    assert stats.acknowledged == 0
    assert feed.get_stats(pids).total_errors == 6

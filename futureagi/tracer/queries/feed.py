"""
DB helpers for the Error Feed API.

Returns typed dataclasses from tracer.types.feed_types — no raw dicts.
Pure data-access layer: no HTTP, no business logic. Service layer composes.
"""

import ast
import json
import re
import statistics
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import numpy as np
import structlog
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    DateTimeField,
    F,
    FloatField,
    Func,
    IntegerField,
    Max,
    Q,
    QuerySet,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, TruncDate
from django.utils import timezone

from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
)
from tracer.models.trace_error_analysis import (
    ClusterSource,
    FeedIssueStatus,
    TraceErrorAnalysis,
    TraceErrorDetail,
    TraceErrorGroup,
)
from tracer.models.trace_grouping import TraceGroupingIssueState
from tracer.models.trace_investigation import (
    TraceInvestigationAttributionEvidence,
    TraceInvestigationFinding,
    TraceInvestigationFindingEvidence,
    TraceInvestigationKeyMoment,
    TraceInvestigationReport,
    TraceInvestigationSource,
    TraceInvestigationTool,
)
from tracer.queries import background_analysis_state, deep_analysis_state
from tracer.services.clickhouse.query_builders.trace_usage import (
    SUMMARY_NAME,
    is_repeated_usage_summary,
)
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.clickhouse.v2.span_reader import CHSpan
from tracer.services.eval_quality import SKIP_REASON, pg_scored_q
from tracer.services.grouping.human_edits import (
    GroupingHumanEditUnavailable,
    edit_grouping_issue,
    is_grouping_issue,
)
from tracer.types.feed_types import (
    CoOccurringIssue,
    DeepAnalysisDispatchResponse,
    DeepAnalysisResponse,
    ErrorName,
    EvaluationResult,
    EventsOverTimePoint,
    FeedDetailCore,
    FeedEscalation,
    FeedListResponse,
    FeedListRow,
    FeedSidebar,
    FeedStats,
    FeedUpdatePayload,
    HeatmapCell,
    KeyMoment,
    OverviewResponse,
    PatternInsight,
    PatternSummary,
    RcaSummary,
    Recommendation,
    RepresentativeTrace,
    RootCause,
    ScoreTrend,
    SidebarAIMetadata,
    SidebarTimeline,
    TraceEvidence,
    TracePreview,
    TracesAggregates,
    TracesListRow,
    TracesTabResponse,
    TraceSummary,
    TrendMetric,
    TrendPoint,
    TrendsTabResponse,
)

if TYPE_CHECKING:
    from tfc.logging.feed_stages import FeedStages

logger = structlog.get_logger(__name__)
User = get_user_model()


# A dict stored as text at the start of output_str, as JSON
# ('{"score": 0, "choice": "Fail"}') or as a Python repr
# ("{'score': 0.5, 'choice': 'Partial'}"). The only capture group is the
# number under its top-level "score" key; the key scan stops at the first
# nested list or dict.
_OUTPUT_STR_SCORE_PATTERN = (
    r"^\s*\{"
    r"[^][{}]*"
    r"""["']score["']\s*:\s*"""
    r"(-?[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?)"
)

# Coerce EvalLogger rows to a 0..1 score in SQL: prefer output_float when set,
# otherwise treat output_bool as 1.0/0.0, otherwise read the numeric "score"
# of a dict stored in output_str. A choices evaluator writes
# {"score": 0, "choice": "Fail"} there and leaves output_float empty.
# output_str also holds plain labels and free text, so that branch matches the
# pattern first and casts only the captured number: any other text scores as
# NULL (no data) and never fails the query.
EVAL_SCORE_EXPR = Case(
    When(output_float__isnull=False, then=F("output_float")),
    When(output_bool=True, then=Value(1.0)),
    When(output_bool=False, then=Value(0.0)),
    When(
        output_str__regex=_OUTPUT_STR_SCORE_PATTERN,
        then=Cast(
            # substring(text, pattern) returns the first capture group.
            Func(
                F("output_str"),
                Value(_OUTPUT_STR_SCORE_PATTERN),
                function="substring",
                output_field=TextField(),
            ),
            FloatField(),
        ),
    ),
    default=None,
    output_field=FloatField(),
)


def _project_eval_rows(project_id) -> QuerySet:
    """EvalLogger rows that belong to ``project_id``, the issue's own project.

    EvalLogger has no project or workspace column, and trace and session ids
    are chosen by the client, so the same id can carry eval rows from another
    project or another organization. Every feed read of eval rows by trace or
    session id starts here, so ownership is settled before any ranking or
    averaging. Ownership comes from the row's eval config, as the passing-trace
    lookup in ``get_cluster_detail`` does. A row with no eval config has no
    owner to check and is left out. No project means no rows.
    """
    if not project_id:
        return EvalLogger.objects.none()
    return EvalLogger.objects.filter(custom_eval_config__project_id=project_id)


# Priority (backend) ↔ severity (frontend) mapping
_PRIORITY_TO_SEVERITY = {
    "urgent": "critical",
    "high": "high",
    "medium": "medium",
    "low": "low",
}
_SEVERITY_TO_PRIORITY = {v: k for k, v in _PRIORITY_TO_SEVERITY.items()}


def priority_to_severity(priority: str | None) -> str:
    return _PRIORITY_TO_SEVERITY.get(priority or "", priority or "medium")


def severity_to_priority(severity: str | None) -> str:
    return _SEVERITY_TO_PRIORITY.get(severity or "", severity or "medium")


def voice_project_ids(project_ids: list[str]) -> set[str]:
    """Subset of project_ids whose traces are voice calls.

    Modality is a project-level fact: a project is voice iff a voice-typed
    simulator AgentDefinition feeds it (via its observability provider).
    Clusters inherit it at read time — nothing is stamped per cluster.
    """
    from simulate.models.agent_definition import AgentDefinition, AgentTypeChoices

    if not project_ids:
        return set()
    rows = AgentDefinition.objects.filter(
        observability_provider__project_id__in=project_ids,
        agent_type=AgentTypeChoices.VOICE,
    ).values_list("observability_provider__project_id", flat=True)
    return {str(pid) for pid in rows}


def is_voice_project(project_id) -> bool:
    """Single-project convenience over voice_project_ids."""
    return bool(voice_project_ids([str(project_id)]))


# ---------------------------------------------------------------------------
# Filters (applied to the base queryset)
# ---------------------------------------------------------------------------


def _base_qs(project_ids: list[str]) -> QuerySet:
    """Base queryset for scanner + eval clusters across one or more projects."""
    # Exclude legacy pre-revamp rows (old agent-compass) that predate
    # feed fields — they have no issue_group and render as fallback K-IDs.
    return (
        TraceErrorGroup.objects.filter(
            project_id__in=project_ids, deleted=False, target_type="error_feed"
        )
        .exclude(issue_group__isnull=True)
        .exclude(issue_state__dirty=True)
        .exclude(issue_state__retired=True)
        # ``success_trace`` (FK → dropped ``tracer_trace``) is only dereferenced
        # in the detail path, which resolves it from CH; list/stats never read it.
        .select_related("project", "assignee")
    )


def _cluster_escalation(cluster: TraceErrorGroup) -> FeedEscalation | None:
    if cluster.status_origin != "system":
        return None
    reason = cluster.escalation_state.get("reason")
    if not isinstance(reason, dict):
        return None
    try:
        return FeedEscalation(
            current_count=reason["current_count"],
            affected_trace_count=reason["affected_trace_count"],
            baseline=reason["baseline"],
            entry_threshold=reason["entry_threshold"],
            recovery_threshold=reason["recovery_threshold"],
            unit=reason["unit"],
            window_start=datetime.fromisoformat(reason["window_start"]),
            window_end=datetime.fromisoformat(reason["window_end"]),
            evaluated_at=datetime.fromisoformat(reason["evaluated_at"]),
            algorithm_version=reason["algorithm_version"],
            policy_revision=reason["policy_revision"],
            input_revision=reason.get("input_revision", 0),
            entry_confirmation_minutes=reason["effective_settings"][
                "entry_confirmation_minutes"
            ],
            recovery_confirmation_minutes=reason["effective_settings"][
                "recovery_confirmation_minutes"
            ],
        )
    except (KeyError, TypeError, ValueError):
        return None


def _cluster_escalation_error(cluster: TraceErrorGroup) -> str | None:
    """Why the latest automatic check failed; ``escalation`` keeps the last success."""
    if cluster.status_origin != "system":
        return None
    error = cluster.escalation_state.get("evaluation_error")
    if not error:
        return None
    return (
        "evidence_unavailable" if error == "CountUnavailable" else "calculation_failed"
    )


def _current_memberships() -> QuerySet:
    """Source-aware active memberships; legacy scanner/eval rows keep their unit."""
    from tracer.services.feed_escalation_inputs import current_memberships

    return current_memberships()


def _members_with_occurrence_time() -> QuerySet:
    """Omega uses report recorded time; old scanner/eval use junction time."""
    return _current_memberships().annotate(
        occurrence_at=Case(
            When(
                cluster__issue_state__isnull=False,
                then=F("finding__report__recorded_at"),
            ),
            default=F("created_at"),
            output_field=DateTimeField(),
        )
    )


def _is_omega_group(cluster_id: str, project_id: str) -> bool:
    return TraceErrorGroup.objects.filter(
        cluster_id=cluster_id,
        project_id=project_id,
        deleted=False,
        target_type="error_feed",
        issue_state__dirty=False,
        issue_state__retired=False,
    ).exists()


def _apply_filters(
    qs: QuerySet,
    *,
    search: str | None = None,
    status: str | None = None,
    severity: str | None = None,
    fix_layer: str | None = None,
    source: str | None = None,
    issue_group: str | None = None,
    time_range_days: int | None = None,
) -> QuerySet:
    if search:
        qs = qs.filter(
            Q(title__icontains=search)
            | Q(issue_group__icontains=search)
            | Q(issue_category__icontains=search)
        )
    if status:
        qs = qs.filter(status=status)
    if severity:
        qs = qs.filter(priority=severity_to_priority(severity))
    if fix_layer:
        qs = qs.filter(fix_layer=fix_layer)
    if source:
        qs = qs.filter(source=source)
    if issue_group:
        qs = qs.filter(issue_group=issue_group)
    if time_range_days:
        since = timezone.now() - timedelta(days=time_range_days)
        qs = qs.filter(last_seen__gte=since)
    return qs


# ---------------------------------------------------------------------------
# Batch helpers (one query for many cluster IDs)
# ---------------------------------------------------------------------------


def _fetch_trends_batch(cluster_pks: list[str], days: int = 14) -> dict:
    """
    Return {cluster_pk: [TrendPoint, ...]} with daily buckets over `days`.

    Buckets come from ErrorClusterTraces.created_at grouped by day.
    """
    if not cluster_pks:
        return {}

    since = timezone.now() - timedelta(days=days)
    rows = (
        _members_with_occurrence_time()
        .filter(
            cluster_id__in=cluster_pks,
            occurrence_at__gte=since,
        )
        .annotate(bucket=TruncDate("occurrence_at"))
        .values("cluster_id", "bucket")
        .annotate(value=Count("id"))
        .order_by("cluster_id", "bucket")
    )

    result: dict = {str(pk): [] for pk in cluster_pks}
    for row in rows:
        pk = str(row["cluster_id"])
        if pk in result:
            bucket = row["bucket"]
            # TruncDate returns date, serializer needs datetime
            if not isinstance(bucket, datetime):
                bucket = datetime.combine(bucket, datetime.min.time(), tzinfo=UTC)
            result[pk].append(TrendPoint(timestamp=bucket, value=row["value"], users=0))
    return result


_MemberKey = tuple[uuid.UUID | None, uuid.UUID | None, uuid.UUID, uuid.UUID]


def _cluster_member_keys(cluster_pks: list[str]) -> list[_MemberKey]:
    """User and session counts need the same keys, not one row per finding."""
    return list(
        _current_memberships()
        .filter(cluster_id__in=cluster_pks)
        .order_by()
        .values_list(
            "trace_id", "trace_session_id", "cluster_id", "cluster__project_id"
        )
        .distinct()
    )


def _fetch_users_affected_batch(members: list[_MemberKey]) -> dict:
    """
    Return {cluster_pk: distinct_end_user_count}.

    A trace can belong to multiple clusters. Count its users once in each
    cluster, including users of every turn of a session member.
    """
    # trace_id → set of cluster_ids it belongs to (one trace can sit in
    # many clusters via separate ECT rows). Session members (trace NULL)
    # fan out to ALL of the session's traces — the user count must cover
    # the whole conversation, not just the representative turn.
    trace_to_clusters: dict[str, set] = {}
    session_to_clusters: dict[str, set] = {}
    # This batch may span projects (get_stats is multi-project); session→trace
    # resolution is multi-tenant-pinned, so group sessions by their project
    # (read off the junction's cluster, never a PG TraceSession row).
    sessions_by_project: dict[str, set[str]] = {}
    # Collect the tenant set so the CH user-count read can prune by primary-key
    # prefix (trace_id sits below project_id in the PK — an unscoped FINAL read
    # can't prune parts). Every trace_id below belongs to one of these projects.
    project_ids: set[str] = set()
    for trace_pk, session_pk, cluster_pk, project_pk in members:
        cid = str(cluster_pk)
        pid = str(project_pk)
        project_ids.add(pid)
        if trace_pk:
            trace_to_clusters.setdefault(str(trace_pk), set()).add(cid)
        elif session_pk:
            session_to_clusters.setdefault(str(session_pk), set()).add(cid)
            sessions_by_project.setdefault(pid, set()).add(str(session_pk))

    for pid, sids in sessions_by_project.items():
        for sid, tids in _session_traces_map(list(sids), pid).items():
            for tid in tids:
                trace_to_clusters.setdefault(tid, set()).update(
                    session_to_clusters[sid]
                )

    if not trace_to_clusters:
        return {}

    # DISTINCT pushed into CH — only user-ids come back, never span payloads.
    with get_reader() as reader:
        users_by_trace = reader.distinct_end_users_by_trace_ids(
            list(trace_to_clusters.keys()), list(project_ids) or None
        )

    # Distinct end_user_id per cluster_id — a trace contributes its users to
    # every cluster it is in (fan-out matches the legacy SQL join).
    users_by_cluster: dict[str, set] = {}
    for tid, users in users_by_trace.items():
        for cid in trace_to_clusters.get(tid, ()):
            users_by_cluster.setdefault(cid, set()).update(users)

    return {cid: len(users) for cid, users in users_by_cluster.items() if users}


def _fetch_sessions_batch(members: list[_MemberKey]) -> dict:
    """Return {cluster_pk: distinct_session_count}.

    Session members carry their session on the junction row; trace members
    resolve theirs from the CH root span's ``trace_session_id`` (the PG
    ``Trace.session`` FK is gone post-cutover). Distinct session ids are counted
    per cluster in Python — mirrors the old cross-store SQL COUNT(DISTINCT).
    """
    # Trace members (no junction session) get their session from CH; batch once,
    # scoped to the members' tenants so the FINAL read prunes by PK prefix
    # (trace_id is below project_id in the primary key).
    trace_ids = {str(tid) for tid, sid, _cid, _pid in members if tid and not sid}
    project_ids = {str(pid) for _tid, _sid, _cid, pid in members if pid}
    ch_sessions: dict[str, str | None] = {}
    if trace_ids:
        with get_reader() as reader:
            ch_sessions = reader.trace_session_ids_by_trace_ids(
                list(trace_ids), list(project_ids) or None
            )

    sessions_by_cluster: dict[str, set] = {}
    for tid, sid, cluster_pk, _pid in members:
        cid = str(cluster_pk)
        session_id = str(sid) if sid else (ch_sessions.get(str(tid)) if tid else None)
        if session_id:
            sessions_by_cluster.setdefault(cid, set()).add(session_id)

    return {cid: len(s) for cid, s in sessions_by_cluster.items() if s}


def _user_and_session_counts(
    cluster_pks: list[str], stages: "FeedStages | None" = None
) -> tuple[dict, dict]:
    members = _cluster_member_keys(cluster_pks)
    if stages is not None:
        stages.move("member_enrich")
        stages.members_selected(len(members))
    return _fetch_users_affected_batch(members), _fetch_sessions_batch(members)


def _fetch_latest_trace_id_batch(cluster_pks: list[str]) -> dict:
    """Return {cluster_pk: latest_trace_id_str}.

    Single Postgres DISTINCT ON query — relies on the
    (cluster, -created_at) index to pick the newest membership row per
    cluster without a per-cluster round-trip.
    """
    if not cluster_pks:
        return {}

    rows = (
        _members_with_occurrence_time()
        .filter(
            cluster_id__in=cluster_pks,
            trace_id__isnull=False,
        )
        .order_by("cluster_id", "-occurrence_at")
        .distinct("cluster_id")
        .values("cluster_id", "trace_id")
    )

    out = {str(r["cluster_id"]): str(r["trace_id"]) for r in rows if r["trace_id"]}

    # Session-membered clusters have trace_id NULL on every junction row —
    # fall back to the newest member session's latest trace.
    missing = [pk for pk in cluster_pks if str(pk) not in out]
    if missing:
        sess_rows = list(
            _members_with_occurrence_time()
            .filter(
                cluster_id__in=missing,
                trace_session_id__isnull=False,
            )
            .order_by("cluster_id", "-occurrence_at")
            .distinct("cluster_id")
            .values("cluster_id", "trace_session_id", "cluster__project_id")
        )
        # This batch may span projects; session→trace resolution is
        # multi-tenant-pinned, so resolve per project (project read off the
        # junction's cluster, never a PG TraceSession row).
        rep_map: dict[str, str] = {}
        sessions_by_project: dict[str, set[str]] = {}
        for r in sess_rows:
            pid = r["cluster__project_id"]
            if pid:
                sessions_by_project.setdefault(str(pid), set()).add(
                    str(r["trace_session_id"])
                )
        for pid, sids in sessions_by_project.items():
            rep_map.update(_session_rep_trace_map(list(sids), pid))
        for r in sess_rows:
            tid = rep_map.get(str(r["trace_session_id"]))
            if tid:
                out[str(r["cluster_id"])] = tid

    return out


# ---------------------------------------------------------------------------
# Row building
# ---------------------------------------------------------------------------


def _row_from_cluster(
    cluster: TraceErrorGroup,
    *,
    trends: list[TrendPoint],
    users_affected: int,
    sessions: int,
    latest_trace_id: str | None,
    modality: str = "text",
) -> FeedListRow:
    """Build a FeedListRow from a TraceErrorGroup + pre-fetched batch data."""
    assignees: list[str] = []
    if cluster.assignee:
        assignees.append(cluster.assignee.email or str(cluster.assignee.id))

    return FeedListRow(
        cluster_id=cluster.cluster_id,
        source=cluster.source or "scanner",
        modality=modality,
        error=ErrorName(
            name=cluster.title or cluster.issue_category or cluster.cluster_id,
            type=cluster.issue_category or cluster.issue_group or "",
        ),
        status=cluster.status,
        status_origin=cluster.status_origin,
        status_revision=cluster.status_revision,
        status_changed_at=cluster.status_changed_at,
        escalation=_cluster_escalation(cluster),
        escalation_error=_cluster_escalation_error(cluster),
        severity=priority_to_severity(cluster.priority),
        severity_assessment_status=cluster.severity_assessment_status,
        severity_source=cluster.severity_source,
        severity_reason=cluster.severity_reason,
        occurrences=cluster.error_count or 0,
        trace_count=cluster.unique_traces or 0,
        fix_layer=cluster.fix_layer.lower() if cluster.fix_layer else None,
        users_affected=users_affected,
        sessions=sessions,
        first_seen=cluster.first_seen,
        last_seen=cluster.last_seen,
        trends=trends,
        assignees=assignees,
        project=cluster.project.name if cluster.project_id else None,
        project_id=str(cluster.project_id) if cluster.project_id else None,
        trace_id=latest_trace_id,
        external_issue_url=cluster.external_issue_url,
        external_issue_id=cluster.external_issue_id,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def list_clusters(
    project_ids: list[str],
    *,
    search: str | None = None,
    status: str | None = None,
    severity: str | None = None,
    fix_layer: str | None = None,
    source: str | None = None,
    issue_group: str | None = None,
    time_range_days: int | None = None,
    sort_by: str = "last_seen",
    sort_dir: str = "desc",
    limit: int = 25,
    offset: int = 0,
    stages: "FeedStages | None" = None,
) -> FeedListResponse:
    """Paginated cluster list for the Feed table across the given projects."""
    qs = _base_qs(project_ids)
    qs = _apply_filters(
        qs,
        search=search,
        status=status,
        severity=severity,
        fix_layer=fix_layer,
        source=source,
        issue_group=issue_group,
        time_range_days=time_range_days,
    )

    # Sort
    valid_sorts = {
        "last_seen",
        "first_seen",
        "error_count",
        "unique_traces",
        "severity",
    }
    if sort_by not in valid_sorts:
        sort_by = "last_seen"
    if sort_by == "severity":
        qs = qs.annotate(
            severity_order=Case(
                When(priority="low", then=Value(0)),
                When(priority="medium", then=Value(1)),
                When(priority="high", then=Value(2)),
                When(priority="urgent", then=Value(3)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        order = "-severity_order" if sort_dir == "desc" else "severity_order"
        qs = qs.order_by(order, "-last_seen")
    else:
        order = f"-{sort_by}" if sort_dir == "desc" else sort_by
        qs = qs.order_by(order)

    total = qs.count()
    clusters = list(qs[offset : offset + limit])
    if stages is not None:
        stages.page_selected(len(clusters))
        if clusters:
            stages.outcome = "ok"
        else:
            stages.outcome = "empty_page" if project_ids else "empty_scope"

    if not clusters:
        return FeedListResponse(data=[], total=total, limit=limit, offset=offset)

    cluster_pks = [str(c.pk) for c in clusters]
    trends_map = _fetch_trends_batch(cluster_pks)
    users_map, sessions_map = _user_and_session_counts(cluster_pks, stages)
    if stages is not None:
        stages.move("latest")
    latest_trace_map = _fetch_latest_trace_id_batch(cluster_pks)
    if stages is not None:
        stages.move("build_rows")
    voice_pids = voice_project_ids([str(c.project_id) for c in clusters])

    rows = [
        _row_from_cluster(
            c,
            trends=trends_map.get(str(c.pk), []),
            users_affected=users_map.get(str(c.pk), 0),
            sessions=sessions_map.get(str(c.pk), 0),
            latest_trace_id=latest_trace_map.get(str(c.pk)),
            modality="voice" if str(c.project_id) in voice_pids else "text",
        )
        for c in clusters
    ]

    return FeedListResponse(data=rows, total=total, limit=limit, offset=offset)


def get_stats(
    project_ids: list[str], *, time_range_days: int | None = None
) -> FeedStats:
    """Top stats bar: counts by status + total affected users."""
    qs = _base_qs(project_ids)
    if time_range_days:
        since = timezone.now() - timedelta(days=time_range_days)
        qs = qs.filter(last_seen__gte=since)

    counts = qs.values("status").annotate(n=Count("id"))
    status_counts = {row["status"]: row["n"] for row in counts}

    total_errors = qs.aggregate(total=Count("id"))["total"] or 0

    cluster_pks = [str(pk) for pk in qs.values_list("pk", flat=True)]
    users_map = _fetch_users_affected_batch(_cluster_member_keys(cluster_pks))
    affected_users = sum(users_map.values())

    return FeedStats(
        total_errors=total_errors,
        escalating=status_counts.get(FeedIssueStatus.ESCALATING, 0),
        for_review=status_counts.get(FeedIssueStatus.FOR_REVIEW, 0),
        reopened=status_counts.get(FeedIssueStatus.REOPENED, 0),
        acknowledged=status_counts.get(FeedIssueStatus.ACKNOWLEDGED, 0),
        resolved=status_counts.get(FeedIssueStatus.RESOLVED, 0),
        affected_users=affected_users,
    )


def get_cluster_detail(
    cluster_id: str, project_ids: list[str] | None = None
) -> FeedDetailCore | None:
    """
    Full detail core for a single cluster.

    If project_ids is None, finds by cluster_id alone (unique in practice since
    cluster_id is hashed from project+content).
    """
    qs = (
        TraceErrorGroup.objects.filter(deleted=False, target_type="error_feed")
        .select_related("project", "assignee", "issue_state")
        .exclude(issue_state__dirty=True)
        .exclude(issue_state__retired=True)
    )
    if project_ids is not None:
        qs = qs.filter(project_id__in=project_ids)
    cluster = qs.filter(cluster_id=cluster_id).first()
    if not cluster:
        return None
    # Only grouping writes issue state; eval and older scan issues have none.
    try:
        stored = cluster.issue_state.mechanism
    except TraceGroupingIssueState.DoesNotExist:
        stored = {}

    cluster_pk = str(cluster.pk)
    trends_map = _fetch_trends_batch([cluster_pk])
    users_map, sessions_map = _user_and_session_counts([cluster_pk])
    latest_trace_map = _fetch_latest_trace_id_batch([cluster_pk])

    row = _row_from_cluster(
        cluster,
        trends=trends_map.get(cluster_pk, []),
        users_affected=users_map.get(cluster_pk, 0),
        sessions=sessions_map.get(cluster_pk, 0),
        latest_trace_id=latest_trace_map.get(cluster_pk),
        modality="voice" if is_voice_project(cluster.project_id) else "text",
    )

    success_trace: TracePreview | None = None
    if cluster.success_trace_id:
        success_trace = _ch_trace_preview(
            str(cluster.success_trace_id), str(cluster.project_id)
        )
    elif cluster.source == ClusterSource.EVAL and cluster.eval_config_id:
        # Eval clusters never get the scanner's KNN success match. A genuine
        # PASSING result for the same eval is the honest "working" reference
        # (powers the failing-vs-working comparison, e.g. voice call compare).
        # Project scope comes off the eval config (project-scoped, PG-resident)
        # instead of the trace/session FK, which points at the dropped tables.
        from tracer.queries.eval_clustering import eval_pass_threshold

        # "Passing" is the rule that classified the failures: a False verdict
        # fails, otherwise a score at or above the eval's pass threshold
        # passes (not only a perfect score).
        passing_q = (
            Q(output_bool=True)
            | Q(output_float__gte=eval_pass_threshold(cluster.eval_config))
        ) & ~Q(output_bool=False)
        # One eval config can run on several targets. Only results at the
        # issue's own target are its reference: a newer pass on another
        # target has no anchor at this one and would hide the real reference.
        if cluster.eval_target_type == EvalTargetType.SESSION:
            # Session evals anchor to the session (trace NULL): find a
            # passing session and represent it by its latest trace.
            _, member_session_ids = _cluster_member_ids(
                cluster.cluster_id, str(cluster.project_id)
            )
            passing_session = (
                EvalLogger.objects.filter(
                    custom_eval_config__project_id=cluster.project_id,
                    custom_eval_config_id=cluster.eval_config_id,
                    target_type=EvalTargetType.SESSION,
                    deleted=False,
                )
                .filter(passing_q, _SCORED_Q)
                .exclude(trace_session_id__in=member_session_ids)
                .order_by("-created_at")
                .values_list("trace_session_id", flat=True)
                .first()
            )
            if passing_session:
                rep_tid = _session_rep_trace_map(
                    [str(passing_session)], str(cluster.project_id)
                ).get(str(passing_session))
                if rep_tid:
                    success_trace = _ch_trace_preview(
                        str(rep_tid), str(cluster.project_id)
                    )
        else:
            member_ids = _trace_ids_for_cluster(
                cluster.cluster_id, str(cluster.project_id)
            )
            # Issues from before the target was recorded have none: take
            # either target that anchors to a trace.
            reference_targets = (
                [cluster.eval_target_type]
                if cluster.eval_target_type
                else [EvalTargetType.SPAN, EvalTargetType.TRACE]
            )
            passing_trace_id = (
                EvalLogger.objects.filter(
                    custom_eval_config__project_id=cluster.project_id,
                    custom_eval_config_id=cluster.eval_config_id,
                    target_type__in=reference_targets,
                    deleted=False,
                )
                .filter(passing_q, _SCORED_Q)
                .exclude(trace_id__in=member_ids)
                .order_by("-created_at")
                .values_list("trace_id", flat=True)
                .first()
            )
            if passing_trace_id:
                success_trace = _ch_trace_preview(
                    str(passing_trace_id), str(cluster.project_id)
                )

    representative_trace: TracePreview | None = None
    if row.trace_id:
        # Session clusters' latest_trace_id is an effective trace (the session's
        # rep) with no junction row — hydrate it from the CH root span.
        representative_trace = _ch_trace_preview(
            str(row.trace_id), str(cluster.project_id)
        )

    rca = RcaSummary(
        synthesis=cluster.rca_synthesis,
        fix=cluster.rca_fix,
        confidence=cluster.rca_confidence,
        evidence_trace_ids=cluster.rca_evidence_trace_ids or [],
        analyzed_at=cluster.rca_at,
        failures_at_run=cluster.rca_failures_at_run,
        trace=cluster.rca_trace or [],
    )

    return FeedDetailCore(
        row=row,
        description=cluster.combined_description,
        fix_hypothesis=stored.get("fix_hypothesis"),
        falsifier=stored.get("falsifier"),
        success_trace=success_trace,
        representative_trace=representative_trace,
        rca=rca,
    )


def update_cluster(
    cluster_id: str,
    project_ids: list[str] | None,
    payload: FeedUpdatePayload,
) -> FeedDetailCore | None:
    """Update status/severity/assignee on a cluster, return fresh detail."""
    qs = TraceErrorGroup.objects.filter(
        cluster_id=cluster_id, deleted=False, target_type="error_feed"
    )
    if project_ids is not None:
        qs = qs.filter(project_id__in=project_ids)
    cluster = qs.first()
    if not cluster:
        return None

    from tracer.services.feed_alerts.events import issue_snapshot, record_issue_event

    with transaction.atomic():
        alert_before = issue_snapshot(cluster)
        if is_grouping_issue(cluster.pk):
            try:
                edit_grouping_issue(
                    cluster.pk,
                    lambda current: _set_cluster_update_fields(
                        current, payload, changed_only=True
                    ),
                    protect_on_intent=payload.status is not None,
                )
            except GroupingHumanEditUnavailable:
                return None
            cluster.refresh_from_db()
        else:
            cluster = qs.select_for_update().first()
            if cluster is None:
                return None
            alert_before = issue_snapshot(cluster)
            update_fields = _set_cluster_update_fields(cluster, payload)
            if update_fields:
                cluster.save(update_fields=[*update_fields, "updated_at"])
        record_issue_event(
            cluster=cluster,
            before=alert_before,
            source_key=f"feed-patch:{uuid.uuid4()}",
        )

    return get_cluster_detail(cluster_id, project_ids)


def _set_cluster_update_fields(
    cluster: TraceErrorGroup,
    payload: FeedUpdatePayload,
    *,
    changed_only: bool = False,
) -> list[str]:
    """Apply the existing PATCH fields; F6 versions only actual changes."""

    update_fields: list[str] = []

    if payload.status is not None:
        if not changed_only or cluster.status != payload.status:
            cluster.status = payload.status
            update_fields.append("status")
        cluster.status_origin = "manual"
        cluster.status_changed_at = timezone.now()
        cluster.status_changed_by_id = payload.actor_id
        cluster.status_revision += 1
        cluster.escalation_next_evaluation_at = None
        update_fields.extend(
            [
                "status_origin",
                "status_changed_at",
                "status_changed_by",
                "status_revision",
                "escalation_next_evaluation_at",
            ]
        )

    if payload.severity is not None:
        for field, value in (
            ("severity_source", "manual"),
            ("severity_assessment_status", "manual"),
            ("severity_reason", "Set by a user."),
        ):
            if not changed_only or getattr(cluster, field) != value:
                setattr(cluster, field, value)
                update_fields.append(field)
        priority = severity_to_priority(payload.severity)
        if not changed_only or cluster.priority != priority:
            cluster.priority = priority
            update_fields.append("priority")

    if payload.assignee_provided:
        user = None
        if payload.assignee:
            user = (
                User.objects.filter(email__iexact=payload.assignee, is_active=True)
                .filter(
                    Q(organization_id=cluster.project.organization_id)
                    | Q(
                        organization_memberships__organization_id=cluster.project.organization_id,
                        organization_memberships__is_active=True,
                        organization_memberships__deleted=False,
                    )
                )
                .distinct()
                .first()
            )
            if user is None:
                raise ValueError(
                    "Assignee is not an active member of this organization"
                )
        if not changed_only or cluster.assignee_id != (user.id if user else None):
            cluster.assignee = user
            update_fields.append("assignee")

    return update_fields


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _safe_str(val) -> str | None:
    """Ensure a value is a plain string (not a dict/list that would serialize as [object Object])."""
    if val is None:
        return None
    if isinstance(val, str):
        return val
    if isinstance(val, (dict, list)):
        import json

        return json.dumps(val, default=str)
    return str(val)


def _trace_input_str(trace) -> str | None:
    if not trace or trace.input is None:
        return None
    return _safe_str(trace.input)


def _trace_output_str(trace) -> str | None:
    if not trace or trace.output is None:
        return None
    return _safe_str(trace.output)


def _ch_trace_preview(trace_id: str, project_id: str) -> TracePreview | None:
    """``TracePreview`` for a trace hydrated from its CH root span — the sole
    source post-cutover (no PG ``Trace`` row). Input/output prefer the typed
    ``input.value``/``output.value`` attrs, falling back to the span's raw
    input/output payload, matching the pass-reel precedence so the same trace
    renders identically across surfaces. ``None`` if the trace has no CH root.

    ``project_id`` is the cluster's project: a trace id can exist in several
    projects and organizations, and the preview must show this project's copy.
    """
    if not trace_id:
        return None
    root = _get_root_span(str(trace_id), project_id)
    if root is None:
        return None
    attrs = root.attrs_string or {}
    input_text = attrs.get("input.value")
    if input_text is None and root.input is not None:
        input_text = _safe_str(root.input)
    output_text = attrs.get("output.value")
    if output_text is None and root.output is not None:
        output_text = _safe_str(root.output)
    return TracePreview(
        trace_id=str(trace_id),
        input=input_text,
        output=output_text,
    )


class _CHTraceShim:
    """Trace-like view backed by the CH root span, for post-cutover traces
    that have no PG ``Trace`` row. Exposes the attributes the row / rep
    builders read (``id``, ``created_at``, ``input``, ``output``)."""

    __slots__ = ("id", "created_at", "input", "output")

    def __init__(self, trace_id: str, root):
        self.id = trace_id
        self.created_at = getattr(root, "start_time", None)
        self.input = getattr(root, "input", None)
        self.output = getattr(root, "output", None)


def _resolve_member_traces(
    trace_ids: list[str],
    project_id: str | None = None,
    *,
    include_unavailable: bool = False,
) -> dict:
    """``{trace_id: trace-like}`` for cluster members, hydrated from the CH
    root span. Post-cutover traces are CH-only (no PG ``Trace`` row), so the
    root span is the sole source for the attrs the row/rep builders read
    (``id``, ``created_at``, ``input``, ``output``). Members with no root span
    in CH are omitted for legacy callers. Omega can keep an unavailable row
    with null content, so a valid finding is not silently erased from a page.

    ``project_id`` (optional) is forwarded so the underlying root read prunes
    by primary-key prefix — see ``_get_root_spans_batch``.
    """
    ids = [str(t) for t in trace_ids if t]
    if not ids:
        return {}
    roots = _get_root_spans_batch(ids, project_id)
    out: dict = {}
    for tid in ids:
        root = roots.get(tid)
        if root is not None or include_unavailable:
            out[tid] = _CHTraceShim(tid, root)
    return out


def _cluster_member_ids(
    cluster_id: str, project_id: str | None = None
) -> tuple[list[str], list[str]]:
    """(trace_ids, session_ids) of the cluster's junction members.

    Session-target eval results anchor their junction row to a TraceSession
    (trace FK NULL), so the two member kinds must be read separately.
    """
    rows = _current_memberships().filter(cluster__cluster_id=cluster_id)
    if project_id is not None:
        rows = rows.filter(cluster__project_id=project_id)
    rows = rows.values_list("trace_id", "trace_session_id")
    trace_ids = [str(t) for t, _ in rows if t]
    session_ids = [str(s) for t, s in rows if s and not t]
    return trace_ids, session_ids


def _session_traces_map(
    session_ids: list[str], project_id: str
) -> dict[str, list[str]]:
    """{session_id: [trace_ids, newest first]} for sessions in one project.

    Membership and root start times both come from ClickHouse, scoped to
    the issue's project. A trace may belong to more than one session.
    """
    if not session_ids:
        return {}
    with get_reader() as reader:
        sid_to_trace_ids = reader.session_trace_ids_map(project_id, session_ids)
        all_trace_ids = {tid for tids in sid_to_trace_ids.values() for tid in tids}
        if not all_trace_ids:
            return {}
        # Order newest-first by the CH root-span start_time (session_trace_ids
        # returns an unordered DISTINCT set; callers require the latest turn
        # first). Cross-store PG ``Trace.created_at`` is gone post-cutover.
        # Single-project (see docstring) — pin the tenant so FINAL prunes by PK.
        start_times: dict[str, datetime | None] = (
            reader.per_trace_root_span_start_times(list(all_trace_ids), [project_id])
        )

    def _rank(tid: str) -> datetime:
        st = start_times.get(tid)
        if st is None:
            return datetime.min.replace(tzinfo=UTC)  # no CH root → sort last
        return st if st.tzinfo else st.replace(tzinfo=UTC)

    out: dict[str, list[str]] = {}
    for sid, tids in sid_to_trace_ids.items():
        if tids:
            out[sid] = sorted(tids, key=_rank, reverse=True)
    return out


def _session_rep_trace_map(session_ids: list[str], project_id: str) -> dict[str, str]:
    """{session_id: the session's latest trace_id} for sessions in one project.

    The feed UI navigates traces; a session member is represented by its
    most recent trace — the turn where a conversation-level failure
    manifests.
    """
    return {
        sid: tids[0]
        for sid, tids in _session_traces_map(session_ids, project_id).items()
    }


def _trace_ids_for_cluster(cluster_id: str, project_id: str) -> list[str]:
    """Navigable trace_ids for a cluster's members.

    Trace/span members contribute their own trace; session members resolve
    to their session's latest trace via ``_session_rep_trace_map``.
    """
    trace_ids, session_ids = _cluster_member_ids(cluster_id, project_id)
    if session_ids:
        trace_ids.extend(_session_rep_trace_map(session_ids, project_id).values())
    return trace_ids


# ---------------------------------------------------------------------------
# Overview tab endpoint
# ---------------------------------------------------------------------------


def _fetch_events_over_time(
    cluster_id: str, days: int = 14, project_id: str | None = None
) -> list[EventsOverTimePoint]:
    """Bucket current occurrences and their distinct end users per day.

    Omega uses report recorded time.
    """
    since = timezone.now() - timedelta(days=days)
    members = _members_with_occurrence_time().filter(
        cluster__cluster_id=cluster_id, occurrence_at__gte=since
    )
    if project_id is not None:
        members = members.filter(cluster__project_id=project_id)
    rows = (
        members.annotate(bucket=TruncDate("occurrence_at"))
        .values("bucket")
        .annotate(errors=Count("id", distinct=False))
        .order_by("bucket")
    )
    users_by_day = _users_by_day(cluster_id, project_id, since)
    return [
        EventsOverTimePoint(
            date=row["bucket"].isoformat() if row["bucket"] else "",
            errors=row["errors"],
            passing=0,
            users=users_by_day.get(row["bucket"], 0),
        )
        for row in rows
    ]


# Words that sklearn's default English stopword list doesn't catch but that
# are scanner-template noise (every brief says "result"/"output"/"task",
# every task says "asks"/"requires"/"returns"). Merged with the vectorizer's
# built-in 'english' list and filtered out AFTER TF-IDF scoring so they
# never surface as insights.
_SCANNER_FILLER_STOPWORDS = frozenset(
    {
        # Structural scanner-template nouns
        "result",
        "results",
        "output",
        "outputs",
        "input",
        "inputs",
        "task",
        "tasks",
        "trace",
        "traces",
        "span",
        "spans",
        "agent",
        "agents",
        "issue",
        "issues",
        "error",
        "errors",
        "step",
        "steps",
        "pipeline",
        "brief",
        "briefs",
        # Task-framing / descriptor verbs that appear in every scanner brief
        "asks",
        "ask",
        "requests",
        "requested",
        "requires",
        "require",
        "returns",
        "returned",
        "contains",
        "contain",
        "includes",
        "include",
        "expected",
        "expect",
        "expects",
        "provide",
        "provides",
        "provided",
        "given",
        "gives",
        "give",
        # Generic verb filler
        "failed",
        "fails",
        "fail",
        "failing",
        "unclear",
    }
)


def _tfidf_distinctive_terms(
    target_doc: str,
    corpus: list[str],
    top_k: int,
    ngram_range: tuple[int, int] = (1, 1),
) -> list[tuple[str, float]]:
    """Rank terms in ``target_doc`` by TF-IDF weight against ``corpus``.

    ``corpus`` must include ``target_doc`` as one of its entries. Returns
    up to ``top_k`` ``(term, score)`` pairs sorted by descending score.
    Empty list on degenerate inputs (corpus <2 docs, empty vocab, etc).
    """
    from sklearn.feature_extraction.text import TfidfVectorizer  # lazy

    if not target_doc or len(corpus) < 2:
        return []
    try:
        target_idx = corpus.index(target_doc)
    except ValueError:
        return []

    try:
        vec = TfidfVectorizer(
            stop_words="english",
            ngram_range=ngram_range,
            lowercase=True,
            min_df=1,
            # Only real alphabetic words of length >=3 — skips numbers and
            # 1-2 char noise; TF-IDF's IDF handles the rest.
            token_pattern=r"(?u)\b[A-Za-z]{3,}\b",
            sublinear_tf=True,
        )
        matrix = vec.fit_transform(corpus)
    except ValueError:
        return []

    row = matrix[target_idx].toarray()[0]
    terms = vec.get_feature_names_out()
    scored = [
        (str(t), float(s))
        for t, s in zip(terms, row, strict=True)
        if s > 0 and str(t) not in _SCANNER_FILLER_STOPWORDS
    ]
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:top_k]


def _current_scanner_findings(project_id: str) -> QuerySet:
    """For F6, brief-derived cards use only findings with active memberships."""
    active_finding_ids = (
        _current_memberships().filter(finding_id__isnull=False).values("finding_id")
    )
    return TraceInvestigationFinding.objects.filter(
        report__project_id=project_id,
        report__is_current=True,
        report__deleted=False,
        cluster__source=ClusterSource.SCANNER,
        deleted=False,
    ).filter(Q(cluster__issue_state__isnull=True) | Q(id__in=active_finding_ids))


def _project_cluster_briefs_corpus(
    project_id: str,
) -> tuple[list[str], list[str]]:
    """One ``(cluster_ids, docs)`` pair per project — each doc is a cluster's
    concatenated scanner issue briefs. Clusters without briefs are skipped.
    Single query, grouped in Python.
    """
    rows = _current_scanner_findings(project_id).values_list(
        "cluster__cluster_id", "statement"
    )

    by_cluster: dict[str, list[str]] = {}
    for cid, brief in rows:
        if not cid or not brief:
            continue
        by_cluster.setdefault(cid, []).append(brief)

    cluster_ids = list(by_cluster.keys())
    corpus = [" ".join(by_cluster[cid]) for cid in cluster_ids]
    return cluster_ids, corpus


def _project_cluster_inputs_corpus(
    project_id: str,
) -> tuple[list[str], list[str], dict]:
    """One doc per cluster = all its traces' root inputs concatenated.

    Returns ``(cluster_ids, docs, cluster_to_trace_inputs)`` where the last
    dict maps ``cluster_id → {trace_id: input_text}`` so callers can count
    how many traces contain a particular term without another round-trip.
    """
    ect_rows = (
        _current_memberships()
        .filter(
            cluster__project_id=project_id,
            cluster__source=ClusterSource.SCANNER,
        )
        .values_list("cluster__cluster_id", "trace_id")
    )
    cluster_to_traces: dict[str, list[str]] = {}
    all_trace_ids: set = set()
    for cid, tid in ect_rows:
        if not cid or not tid:
            continue
        tid_str = str(tid)
        cluster_to_traces.setdefault(cid, []).append(tid_str)
        all_trace_ids.add(tid_str)

    if not all_trace_ids:
        return [], [], {}

    # We only need each trace's first root input.value, so read parentless spans
    # project-scoped + lean (input.value lives in attrs_string, kept real) rather
    # than every span with the fat columns — the widest read in the feed.
    with get_reader() as reader:
        all_spans = reader.roots_by_trace_ids(
            list(all_trace_ids), project_id=str(project_id)
        )
    trace_input: dict[str, str] = {}
    for span in all_spans:
        if span.parent_span_id:  # root = parent_span_id is "" (CHSpan default)
            continue
        tid_str = str(span.trace_id)
        if tid_str in trace_input:
            continue  # first root wins, matches PG one-row-per-trace semantics
        text = (span.attrs_string or {}).get("input.value", "") or ""
        if text:
            trace_input[tid_str] = str(text)

    cluster_ids: list[str] = []
    corpus: list[str] = []
    per_cluster_inputs: dict = {}
    for cid, tids in cluster_to_traces.items():
        inputs = {tid: trace_input[tid] for tid in tids if tid in trace_input}
        if not inputs:
            continue
        cluster_ids.append(cid)
        corpus.append(" ".join(inputs.values()))
        per_cluster_inputs[cid] = inputs
    return cluster_ids, corpus, per_cluster_inputs


def _cluster_highlight_terms(
    cluster_id: str, project_id: str, top_k: int = 10
) -> list[str]:
    """TF-IDF-distinctive terms for this cluster's briefs vs the rest of
    the project. Used to light up matching substrings in the failing trace
    evidence reel.
    """
    cluster_ids, corpus = _project_cluster_briefs_corpus(project_id)
    if cluster_id not in cluster_ids:
        return []
    target = corpus[cluster_ids.index(cluster_id)]
    return [term for term, _ in _tfidf_distinctive_terms(target, corpus, top_k)]


# ── Statistical helpers (effect-size vs the KNN-passing baseline) ──────────


def _log_odds_distinctive(
    fail_docs: list[str],
    base_docs: list[str],
    ngram_range: tuple[int, int] = (2, 3),
    min_z: float = 1.96,
    top_k: int = 8,
) -> list[tuple[str, float, int, int]]:
    """Monroe et al. "Fightin' Words" weighted log-odds z-score with an
    informative Dirichlet prior, for n-grams distinctive to ``fail_docs`` vs
    ``base_docs``. Returns ``(term, z, df_fail, df_base)`` (z >= ``min_z``,
    sorted by z desc then longer-phrase-first). df_* counts come from the SAME
    tokenization — do NOT re-match the stripped n-gram against raw text.

    Prior alpha_w = a0 * p_w (p_w = pooled frequency), with a0 = |V| — a light
    one-pseudo-count-per-term regularizer that tames rare-term inflation on
    small-N clusters without using the raw pooled count (which over-weights
    merely-frequent terms). For term w::

        delta = log((y_f+a)/(n_f+a0-y_f-a)) - log((y_b+a)/(n_b+a0-y_b-a))
        z     = delta / sqrt(1/(y_f+a) + 1/(y_b+a))
    """
    from sklearn.feature_extraction.text import CountVectorizer  # lazy

    if not fail_docs or not base_docs:
        return []
    try:
        vec = CountVectorizer(
            stop_words="english",
            ngram_range=ngram_range,
            lowercase=True,
            token_pattern=r"(?u)\b[A-Za-z]{3,}\b",
            min_df=2,
        )
        matrix = vec.fit_transform(fail_docs + base_docs)
    except ValueError:
        return []

    n = len(fail_docs)
    y_f = np.asarray(matrix[:n].sum(axis=0)).ravel().astype(float)
    y_b = np.asarray(matrix[n:].sum(axis=0)).ravel().astype(float)
    # Document frequencies from the same matrix (binarized) — the honest
    # "how many docs contain this n-gram", immune to the stopword-gap regex
    # mismatch a raw-text re-match would suffer.
    binm = matrix > 0
    df_f = np.asarray(binm[:n].sum(axis=0)).ravel().astype(int)
    df_b = np.asarray(binm[n:].sum(axis=0)).ravel().astype(int)
    # Informative Dirichlet prior (Monroe): alpha_w = a0 * background-share,
    # the pooled (fail+base) corpus as the empirical background and prior mass
    # a0 = |V| (~one pseudo-count per term) as a light regularizer. Scaling to
    # |V| — rather than the raw pooled count (a0 = corpus size) — is what stops
    # the prior from swamping the data and over-weighting frequent terms.
    pooled = y_f + y_b
    pooled_total = float(pooled.sum())
    n_f = float(y_f.sum())
    n_b = float(y_b.sum())
    if pooled_total <= 0 or n_f <= 0 or n_b <= 0:
        return []
    a0 = float(len(pooled))  # |V| — total prior mass / shrinkage strength
    alpha = a0 * pooled / pooled_total  # sum(alpha) == a0

    eps = 1e-9
    f_num = y_f + alpha
    b_num = y_b + alpha
    # Denominators are >= 0 by construction (n>=y, alpha>=count); clamp the
    # degenerate all-same-term case so log/sqrt never blow up.
    f_den = np.maximum(n_f + a0 - f_num, eps)
    b_den = np.maximum(n_b + a0 - b_num, eps)
    delta = np.log(f_num / f_den) - np.log(b_num / b_den)
    var = 1.0 / np.maximum(f_num, eps) + 1.0 / np.maximum(b_num, eps)
    z = delta / np.sqrt(var)

    terms = vec.get_feature_names_out()
    scored = [
        (str(terms[i]), float(z[i]), int(df_f[i]), int(df_b[i]))
        for i in range(len(terms))
        if z[i] >= min_z and str(terms[i]) not in _SCANNER_FILLER_STOPWORDS
    ]
    # z desc, then longer phrase first — when correlated n-grams tie on z,
    # "billing api timed out" reads better than the "api timed" fragment.
    scored.sort(key=lambda r: (round(r[1], 3), r[0].count(" ")), reverse=True)
    return scored[:top_k]


def _readable_phrase(
    scored: list[tuple[str, float, int, int]],
) -> tuple[str, float, int, int] | None:
    """Pick the most readable phrase from log-odds output: among the terms
    whose z is within 15% of the top, prefer the longest (most words) — turns
    "api timed" into "billing api timed out" without dropping signal."""
    if not scored:
        return None
    top_z = scored[0][1]
    near = [r for r in scored if r[1] >= 0.85 * top_z]
    return max(near, key=lambda r: r[0].count(" "))


def _root_input_texts(trace_ids: list[str], project_id: str) -> dict[str, str]:
    """{trace_id: root-span ``input.value``} for the given traces. Powers the
    failing-vs-passing input corpora for the distinctive-topic builder.

    ``project_id`` (single tenant — both corpora belong to the cluster's
    project) pins the root read so its FINAL scan prunes by primary-key prefix."""
    roots = _get_root_spans_batch(trace_ids, project_id)
    out: dict[str, str] = {}
    for tid, root in roots.items():
        text = (root.attrs_string or {}).get("input.value") or root.input or ""
        if text:
            out[str(tid)] = str(text)
    return out


# Short TTL for the project-wide KNN baseline (item below). The baseline is a
# statistical contrast set, not a correctness-critical read, so a few minutes of
# staleness is acceptable in exchange for keeping the linear vector scan off the
# synchronous overview/detail path on repeat hits.
_BASELINE_CACHE_TTL = 300  # 5 minutes


def _baseline_cache_key(cluster_id: str, project_id: str, k: int) -> str:
    return f"feed_passing_baseline:{project_id}:{cluster_id}:{k}"


def _passing_baseline_trace_ids(
    cluster_id: str, project_id: str, exclude: list[str], k: int = 120
) -> list[str]:
    """Up to ``k`` KNN-passing trace_ids for the cluster's representative input.

    A linear vector scan whose cost scales with project volume, not cluster
    size. Cached in the Django cache (short TTL, keyed by project + cluster + k)
    so the scan runs at most once per TTL instead of on every overview/detail
    request — the result is a statistical contrast set, so brief staleness is
    fine. ``exclude`` is the cluster's own members and is functionally determined
    by ``cluster_id`` within a TTL, so it stays out of the key. A proper async
    precompute (write the baseline once at cluster time) remains a follow-up; the
    builders below are unchanged when it moves.
    """
    cache_key = _baseline_cache_key(cluster_id, project_id, k)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    # Lazy import: scan_clustering pulls the ClickHouse + embedding stack,
    # which shouldn't load on every feed-query import.
    from tracer.queries.scan_clustering import (
        find_success_trace_baseline,
        get_cluster_trace_embeddings,
    )

    rep = get_cluster_trace_embeddings(cluster_id, project_id)
    if not rep:
        return []
    _rep_tid, embedding = rep
    baseline = find_success_trace_baseline(
        embedding, project_id, k=k, exclude_trace_ids=exclude
    )
    result = [tid for tid, _dist in baseline]
    cache.set(cache_key, result, _BASELINE_CACHE_TTL)
    return result


def _kfmt(n: float) -> str:
    """Compact token count: 8200 -> '8.2k', 420 -> '420'."""
    return f"{n / 1000:.1f}k" if n >= 1000 else f"{int(round(n))}"


# ── Individual insight builders ───────────────────────────────────────────
#
# Each returns a PatternInsight | None. None = effect below the firing floor
# (the stat test is the GATE, not the message). The picker ranks firing
# builders by normalized ``effect`` (0..1) and renders the top 4. Card copy
# is plain-English and number-light; stat rigor lives in ``evidence`` (tooltip
# only), never in the headline/detail strings.


def _insight_distinctive_topic(
    cluster_id: str, project_id: str, trace_ids: list[str], baseline_ids: list[str]
) -> PatternInsight | None:
    """A topic these failing inputs share that working runs don't — log-odds
    of failing root-inputs vs the KNN-passing baseline."""
    if not baseline_ids:
        return None
    fail_texts = list(_root_input_texts(trace_ids, project_id).values())
    base_texts = list(_root_input_texts(baseline_ids, project_id).values())
    if len(fail_texts) < 2 or len(base_texts) < 2:
        return None
    picked = _readable_phrase(_log_odds_distinctive(fail_texts, base_texts, (2, 3)))
    if not picked:
        return None
    term, z, hits, base_hits = picked
    total = len(fail_texts)
    # z (>=1.96) is the statistical gate; just require the phrase to actually
    # recur (>=2 docs) so the rendered "X% of these" count isn't a single-doc
    # fluke.
    if hits < 2:
        return None
    fail_pct = round(100 * hits / total)
    base_pct = round(100 * base_hits / len(base_texts))
    return PatternInsight(
        title="Shared input topic",
        value=f"{fail_pct}%",
        caption=f'share topic **"{term}"** · vs {base_pct}% of working runs',
        effect=min(1.0, float(z) / 10.0),
        evidence={
            "test": "log-odds w/ Dirichlet prior (Monroe)",
            "z": round(float(z), 2),
            "fail_pct": fail_pct,
            "baseline_pct": base_pct,
            "baseline": f"{len(base_texts)} KNN-passing traces",
        },
    )


def _insight_brief_phrase(cluster_id: str, project_id: str) -> PatternInsight | None:
    """Phrase distinctive to this scanner cluster's briefs vs the rest of the
    project's clusters (log-odds). Passing traces have no briefs, so the
    contrast here is other clusters — not the passing baseline.

    Briefs are fed as individual docs (NOT concatenated) so the log-odds
    document-frequency prior is meaningful — concatenating to one-doc-per-side
    would make ``min_df`` require a term in both sides and kill every
    distinctive n-gram.
    """
    rows = (
        _current_scanner_findings(project_id)
        .exclude(statement="")
        .values_list("cluster__cluster_id", "statement")
    )
    mine: list[str] = []
    others: list[str] = []
    for cid, brief in rows:
        (mine if cid == cluster_id else others).append(brief)
    if len(mine) < 2 or len(others) < 2:
        return None
    picked = _readable_phrase(_log_odds_distinctive(mine, others, (2, 3)))
    if not picked:
        return None
    term, z, hits, _base_hits = picked
    total = len(mine)
    if hits < 2:
        return None
    return PatternInsight(
        title="Common failure phrase",
        value=f"{hits} / {total}",
        caption=f'scans flag **"{term}"** · rare in other clusters',
        effect=min(1.0, float(z) / 10.0),
        evidence={
            "test": "log-odds w/ Dirichlet prior (Monroe)",
            "z": round(float(z), 2),
            "hits": hits,
            "total": total,
            "baseline": "other clusters' briefs in this project",
        },
    )


def _insight_distribution_shift(
    fail_totals: dict, baseline_totals: dict, metric: str
) -> PatternInsight | None:
    """KS two-sample on a per-trace numeric (``latency`` or ``tokens``) vs the
    passing baseline. Fires when the distributions differ (p < 0.05) AND the
    failing side is materially larger (median ratio >= 1.5)."""
    from scipy.stats import ks_2samp  # lazy

    def _pick(totals: dict) -> list[float]:
        vals = []
        for lat, prompt, completion in totals.values():
            v = lat if metric == "latency" else (prompt or 0) + (completion or 0)
            if v:
                vals.append(float(v))
        return vals

    fail_vals = _pick(fail_totals)
    base_vals = _pick(baseline_totals)
    if len(fail_vals) < 3 or len(base_vals) < 3:
        return None
    try:
        ks = ks_2samp(fail_vals, base_vals)
    except ValueError:
        return None
    if ks.pvalue > 0.05:
        return None
    fail_med = float(np.median(fail_vals))
    base_med = float(np.median(base_vals))
    if base_med <= 0 or fail_med / base_med < 1.5:
        return None
    ratio = fail_med / base_med
    evidence = {
        "test": "KS two-sample",
        "p_value": round(float(ks.pvalue), 4),
        "ks_stat": round(float(ks.statistic), 3),
        "fail_median": round(fail_med, 1),
        "baseline_median": round(base_med, 1),
        "baseline": f"{len(base_vals)} KNN-passing traces",
    }
    if metric == "latency":
        fs, bs = fail_med / 1000.0, base_med / 1000.0
        caption = f"vs **~{bs:.1f}s** on working runs"
        if fs >= 10:
            caption += " · likely timing out"
        return PatternInsight(
            title="Latency shift",
            value=f"~{fs:.1f}s",
            caption=caption,
            effect=min(1.0, (ratio - 1.0) / 4.0),
            evidence=evidence,
        )
    return PatternInsight(
        title="Token usage",
        value=f"~{_kfmt(fail_med)}",
        caption=f"vs **~{_kfmt(base_med)}** tokens on working runs",
        effect=min(1.0, (ratio - 1.0) / 4.0),
        evidence=evidence,
    )


def _insight_missing_tool(
    trace_ids: list[str], *, project_id: str | None
) -> PatternInsight | None:
    """A tool the agent had available but didn't use — the most actionable
    scanner signal ("the missing step").

    Reads only ``project_id``'s reports (the issue's own project): the same
    trace id can carry a report from another project or another organization.
    No project means no reports."""
    if not trace_ids or not project_id:
        return None
    reports = list(
        TraceInvestigationReport.objects.filter(
            project_id=project_id,
            trace_id__in=trace_ids,
            is_current=True,
            deleted=False,
        ).values_list("id", flat=True)
    )
    tools_by_report: dict = {}
    for report_id, role, name in TraceInvestigationTool.objects.filter(
        report_id__in=reports, deleted=False
    ).values_list("report_id", "role", "name"):
        tools_by_report.setdefault(report_id, {}).setdefault(role, set()).add(name)
    missing_counter: Counter = Counter()
    traces_with_tools = 0
    for tools in tools_by_report.values():
        available = tools.get("available", set())
        if not available:
            continue
        traces_with_tools += 1
        called = tools.get("called", set())
        for tool in available - called:
            missing_counter[tool] += 1
    if not missing_counter or traces_with_tools == 0:
        return None
    top_tool, top_n = missing_counter.most_common(1)[0]
    if top_n < max(2, (traces_with_tools + 1) // 2):
        return None
    never = top_n == traces_with_tools
    if never:
        caption = f"never called **{top_tool}** — could be the missing step"
    else:
        caption = f"skipped **{top_tool}** in these runs"
    return PatternInsight(
        title="Missing step",
        value=f"{top_n} / {traces_with_tools}",
        caption=caption,
        effect=top_n / traces_with_tools,
        evidence={
            "tool": top_tool,
            "missing_in": top_n,
            "traces_with_tools": traces_with_tools,
        },
    )


def _insight_judge_phrase(cluster_id: str, project_id: str) -> PatternInsight | None:
    """Eval twin of ``_insight_brief_phrase``: phrase distinctive to this
    cluster's judge explanations vs the project's other eval clusters
    (log-odds). Eval clusters often have no scanner briefs and no KNN
    passing baseline (the embedding pass may never have run for the
    project), so the contrast is other eval clusters — same shape as the
    scanner brief contrast."""
    rows = (
        _current_memberships()
        .filter(
            cluster__project_id=project_id,
            cluster__source=ClusterSource.EVAL,
            eval_logger__isnull=False,
        )
        .exclude(eval_logger__eval_explanation__isnull=True)
        .exclude(eval_logger__eval_explanation="")
        .values_list("cluster__cluster_id", "eval_logger__eval_explanation")
    )
    mine: list[str] = []
    others: list[str] = []
    for cid, explanation in rows:
        (mine if cid == cluster_id else others).append(explanation)
    if len(mine) < 2 or len(others) < 2:
        return None
    picked = _readable_phrase(_log_odds_distinctive(mine, others, (2, 3)))
    if not picked:
        return None
    term, z, hits, _base_hits = picked
    if hits < 2:
        return None
    return PatternInsight(
        title="Common evaluator finding",
        value=f"{hits} / {len(mine)}",
        caption=f'evaluators flag **"{term}"** · rare in other clusters',
        effect=min(1.0, float(z) / 10.0),
        evidence={
            "test": "log-odds w/ Dirichlet prior (Monroe)",
            "z": round(float(z), 2),
            "hits": hits,
            "total": len(mine),
        },
    )


def _scanner_key_moments(
    trace_ids: list[str], *, project_id: str | None
) -> list[KeyMoment]:
    """Deduped key moments from current investigation reports (max 8).

    Only ``project_id``'s reports count (see ``_insight_missing_tool``)."""
    if not trace_ids or not project_id:
        return []
    rows = TraceInvestigationKeyMoment.objects.filter(
        report__project_id=project_id,
        report__trace_id__in=trace_ids,
        report__is_current=True,
        report__deleted=False,
        deleted=False,
    ).values_list("kevinified", "verbatim")
    seen: set = set()
    out: list[KeyMoment] = []
    for kevinified, verbatim in rows:
        if not kevinified or kevinified in seen:
            continue
        seen.add(kevinified)
        out.append(KeyMoment(kevinified=kevinified, verbatim=verbatim or ""))
        if len(out) >= 8:
            return out
    return out


def _fetch_pattern_summary(
    cluster_id: str, project_id: str | None = None
) -> PatternSummary:
    """Adaptive Pattern Summary: effect-size cards vs the KNN-passing baseline.

    Runs all applicable builders, keeps the ones that clear their firing floor
    (the stat test is the gate), ranks by normalized effect size, renders the
    top 4. Fewer than 4 strong cards is fine — better than 4 with 2 weak.

    Computed live on every overview request today — KNN baseline + several
    CountVectorizer/KS fits over corpora that scale with project size. No cache
    exists yet (no field reads or writes one); moving this to an async
    precompute that materializes the result is a tracked follow-up. The builders
    don't change when it moves.
    """
    cluster_qs = _cluster_qs_for_access(cluster_id)
    if project_id is not None:
        cluster_qs = cluster_qs.filter(project_id=project_id)
    cluster = cluster_qs.first()
    if not cluster:
        return PatternSummary()

    project_id = str(cluster.project_id)
    trace_ids = _trace_ids_for_cluster(cluster_id, project_id)
    is_scanner = cluster.source == ClusterSource.SCANNER

    baseline_ids = _passing_baseline_trace_ids(
        cluster_id, project_id, exclude=trace_ids
    )

    # Shared builders (both sources) compare vs the KNN-passing baseline.
    candidates: list[PatternInsight | None] = [
        _insight_distinctive_topic(cluster_id, project_id, trace_ids, baseline_ids),
    ]
    if baseline_ids:
        # The same per-trace aggregate supplies both latency and token counts.
        fail_totals = _get_trace_totals_batch(trace_ids, project_id)
        baseline_totals = _get_trace_totals_batch(baseline_ids, project_id)
        for metric in ("latency", "tokens"):
            candidates.append(
                _insight_distribution_shift(fail_totals, baseline_totals, metric)
            )
    # Scanner-only builders (no passing counterpart for briefs / scan meta).
    if is_scanner:
        candidates.append(_insight_missing_tool(trace_ids, project_id=project_id))
        candidates.append(_insight_brief_phrase(cluster_id, project_id))
    else:
        candidates.append(_insight_judge_phrase(cluster_id, project_id))

    firing = [c for c in candidates if c is not None]
    firing.sort(key=lambda c: c.effect, reverse=True)
    insights = firing[:4]

    key_moments = (
        _scanner_key_moments(trace_ids, project_id=project_id) if is_scanner else []
    )
    return PatternSummary(insights=insights, key_moments=key_moments)


def _get_root_span(trace_id: str, project_id: str | None = None) -> CHSpan | None:
    """Root span = no parent (NULL or empty string).

    Single-trace convenience — delegates to roots_by_trace_ids which
    queries only root spans (parent_span_id = '') instead of listing
    every span. Returns the latest root per the batch helper's ordering.
    ``project_id`` pins the read to one project's copy of the trace.
    """
    roots = _get_root_spans_batch([str(trace_id)], project_id)
    return roots.get(str(trace_id))


def _get_root_spans_batch(trace_ids: list[str], project_id: str | None = None) -> dict:
    """Return {trace_id_str: CHSpan} -- latest root span per trace.

    ``project_id`` (optional, single tenant) pins the CH read so the root-span
    FINAL scan prunes by primary-key prefix instead of relying on the trace_id
    bloom alone — on a large tenant an unscoped batch reads hundreds of granules
    across every part. Pass it wherever the caller knows the traces' project.
    """
    if not trace_ids:
        return {}
    with get_reader() as reader:
        spans = reader.roots_by_trace_ids(
            [str(t) for t in trace_ids], project_id=project_id
        )
    out: dict = {}
    # CH orders by (trace_id, start_time, id) ASC; we want the latest root
    # per trace_id, so a pass that always overwrites keeps the newest.
    for span in spans:
        out[str(span.trace_id)] = span
    return out


def _get_trace_totals(
    trace_id: str,
) -> tuple[int | None, int | None, int | None]:
    """Return (latency_ms, prompt_tokens, completion_tokens) aggregated from spans.

    Single-trace convenience -- uses _get_trace_totals_batch under the
    hood so the CH query shape is identical.
    """
    totals = _get_trace_totals_batch([str(trace_id)])
    return totals.get(str(trace_id), (None, None, None))


def _get_trace_totals_batch(
    trace_ids: list[str], project_id: str | None = None
) -> dict:
    """Return {trace_id_str: (latency, prompt, completion)} aggregated from spans.

    Summed CH-side — three ints per trace come back, not the span payloads.
    ``project_id`` (optional) prunes the scan by primary-key prefix.
    """
    if not trace_ids:
        return {}
    with get_reader() as reader:
        return reader.totals_by_trace_ids(
            [str(t) for t in trace_ids], [project_id] if project_id else None
        )


_SPAN_EVAL_SCORE_Q = Q(target_type=EvalTargetType.SPAN)
_SESSION_EVAL_SCORE_Q = Q(target_type=EvalTargetType.SESSION)
# ADD110: a late span's eval is not assessed; it is left out of every score.
# A persisted late-input skip row is left out the same way (``is_not_assessed``).
_SCORED_Q = pg_scored_q("observation_span__") & ~Q(
    status=EvalEntryStatus.SKIPPED, skipped_reason=SKIP_REASON
)
# Shown for a metric with nothing to measure, so an empty window is not read as 0.
_NO_DATA = "—"


def _cluster_eval_score_q(cluster: TraceErrorGroup | None) -> Q:
    """Which EvalLogger rows score a cluster's member traces.

    Scanner and Omega issues average span-level evals. An eval issue is scored
    by its own eval at its own unit; a span-only read gives a trace-target eval
    issue no score at all, and gives a session issue other evaluators' span
    scores. Session rows carry no trace, so trace reads find nothing and fall
    back to ``_avg_session_eval_score`` with ``_cluster_session_score_q``.
    """
    if (
        cluster is None
        or cluster.source != ClusterSource.EVAL
        or cluster.eval_target_type
        not in (EvalTargetType.TRACE, EvalTargetType.SPAN, EvalTargetType.SESSION)
    ):
        return _SPAN_EVAL_SCORE_Q
    score_q = Q(target_type=cluster.eval_target_type)
    if cluster.eval_config_id:
        score_q &= Q(custom_eval_config_id=cluster.eval_config_id)
    return score_q


def _cluster_session_score_q(cluster: TraceErrorGroup | None) -> Q:
    """Which session-target EvalLogger rows score a cluster's session members.

    A session eval issue reads only its own eval; any other issue keeps every
    session-target eval.
    """
    if (
        cluster is not None
        and cluster.source == ClusterSource.EVAL
        and cluster.eval_target_type == EvalTargetType.SESSION
    ):
        return _cluster_eval_score_q(cluster)
    return _SESSION_EVAL_SCORE_Q


def _cluster_judge_q(cluster: TraceErrorGroup) -> Q:
    """Which EvalLogger rows explain an issue's member traces and sessions.

    An eval issue explains its own evaluator at its own unit, including
    sessions. Issues from before the target was recorded have no unit, so
    their own evaluator is read at every target; another evaluator's
    reasoning is never quoted. Scanner and Omega issues keep their
    trace-wide judge selection.
    """
    if cluster.source != ClusterSource.EVAL:
        return Q()
    if not cluster.eval_target_type:
        return Q(custom_eval_config_id=cluster.eval_config_id)
    return Q(
        target_type=cluster.eval_target_type,
        custom_eval_config_id=cluster.eval_config_id,
    )


def _get_trace_score(trace_id: str) -> float | None:
    """Average EvalLogger score across span-level evals on the trace.

    PR3: target_type='span' keeps this average comparable to its pre-row_type
    behaviour. Trace-level evals (PR4) are a different semantic unit (one
    per trace, not per span); their score should surface separately.

    Bool-typed evals contribute via EVAL_SCORE_EXPR (0/1) — sim/voice
    clusters need this or output_bool-only evals silently score 0.

    Only ``project_id``'s eval rows count (see ``_project_eval_rows``).
    """
    return EvalLogger.objects.filter(
        _SCORED_Q, trace_id=trace_id, target_type="span"
    ).aggregate(avg=Avg(EVAL_SCORE_EXPR))["avg"]


def _project_eval_rows_q(project_id: str) -> Q:
    """The EvalLogger rows an issue's reads may keep for ``project_id``.

    A trace id can be held by projects of several organizations, and an
    evaluation row names a trace id and a span id, so a row on a trace is not
    the issue's by its trace id alone. A row with an eval config is the
    project's when the config is: every config belongs to one project, so
    Postgres decides it here. A row with no config is selected here and kept
    only when ``_configless_span_keys`` finds its span in the project. The
    annotation queue's evaluation columns attribute rows the same way: the
    config's project, else the span's project.
    """
    return Q(custom_eval_config__project_id=project_id) | Q(
        custom_eval_config__isnull=True
    )


def _configless_span_keys(project_id: str, pairs, *, caller: str) -> set:
    """``{(trace_id, span_id)}``: the pairs among *pairs* that are spans the
    project holds in ClickHouse on that trace.

    *pairs* are the (trace, span) ids of the selected rows that carry no eval
    config. One batched read per call (``ch_span_trace_keys``: one lean read
    per 500 span ids) and none when *pairs* names no span. A failed read
    returns an empty set, so the caller keeps no config-less row (FAIL
    CLOSED); the helper logs it once.
    """
    span_ids = {str(span_id) for _trace_id, span_id in pairs if span_id}
    if not span_ids:
        return set()
    from model_hub.utils.annotation_queue_helpers import ch_span_trace_keys

    keys = ch_span_trace_keys({str(project_id): span_ids}, caller=caller)
    return {(trace_id, span_id) for _project_id, trace_id, span_id in keys}


def _get_trace_scores_batch(
    trace_ids: list[str], project_id: str, score_q: Q = _SPAN_EVAL_SCORE_Q
) -> dict:
    """Return {trace_id_str: avg eval score}; bool counted as 0/1.

    Only the rows ``_project_eval_rows_q`` keeps for ``project_id`` count.
    Postgres returns one (sum, count) row per scored (trace, span, config);
    the kept rows are averaged here, since a row with no config counts only
    after its span read.
    """
    if not trace_ids:
        return {}
    rows = list(
        EvalLogger.objects.filter(
            score_q, _SCORED_Q, _project_eval_rows_q(project_id), trace_id__in=trace_ids
        )
        .order_by()
        .values("trace_id", "observation_span_id", "custom_eval_config_id")
        .annotate(total=Sum(EVAL_SCORE_EXPR), scored=Count(EVAL_SCORE_EXPR))
        .filter(scored__gt=0)
    )
    held = _configless_span_keys(
        project_id,
        [
            (r["trace_id"], r["observation_span_id"])
            for r in rows
            if r["custom_eval_config_id"] is None
        ],
        caller="feed_trace_scores",
    )
    sums: dict[str, list] = {}
    for r in rows:
        trace_id = str(r["trace_id"])
        span_key = (trace_id, str(r["observation_span_id"]))
        if r["custom_eval_config_id"] is None and span_key not in held:
            continue
        acc = sums.setdefault(trace_id, [0.0, 0])
        acc[0] += r["total"]
        acc[1] += r["scored"]
    return {trace_id: total / scored for trace_id, (total, scored) in sums.items()}


def _get_investigation_reports_batch(trace_ids: list[str], project_id: str) -> dict:
    """Return the current, project-scoped report for each trace."""
    if not trace_ids:
        return {}
    rows = TraceInvestigationReport.objects.filter(
        project_id=project_id,
        trace_id__in=trace_ids,
        is_current=True,
        deleted=False,
    ).prefetch_related("key_moments", "evidence_receipts")
    return {str(report.trace_id): report for report in rows}


def _cluster_findings_by_trace(
    cluster_id: str, project_id: str, trace_ids: list[str]
) -> dict[str, list]:
    """Current issue findings and their own citations, never report-wide receipts."""
    if not trace_ids:
        return {}
    finding_ids = list(
        _current_memberships()
        .filter(
            cluster__cluster_id=cluster_id,
            cluster__project_id=project_id,
            trace_id__in=trace_ids,
            finding_id__isnull=False,
        )
        .values_list("finding_id", flat=True)
        .distinct()
    )
    findings = list(
        TraceInvestigationFinding.objects.filter(
            id__in=finding_ids,
            report__project_id=project_id,
            report__trace_id__in=trace_ids,
            report__is_current=True,
            report__deleted=False,
            deleted=False,
        )
        .select_related("report")
        .prefetch_related("attributions")
        .order_by("ordinal")
    )
    allowed_ids = {finding.id for finding in findings}
    citations: dict = {finding_id: {} for finding_id in allowed_ids}
    for link in (
        TraceInvestigationFindingEvidence.objects.filter(
            finding_id__in=allowed_ids,
            deleted=False,
            evidence__deleted=False,
            evidence__report_id=F("finding__report_id"),
        )
        .select_related("evidence")
        .order_by("evidence__ordinal")
    ):
        citations[link.finding_id].setdefault(None, []).append(link.evidence)
    for link in (
        TraceInvestigationAttributionEvidence.objects.filter(
            attribution__finding_id__in=allowed_ids,
            deleted=False,
            evidence__deleted=False,
            evidence__report_id=F("attribution__finding__report_id"),
        )
        .select_related("evidence", "attribution")
        .order_by("evidence__ordinal")
    ):
        citations[link.attribution.finding_id].setdefault(
            link.attribution.role, []
        ).append(link.evidence)
    result: dict[str, list] = {}
    for finding in findings:
        result.setdefault(str(finding.report.trace_id), []).append(
            (finding, citations[finding.id])
        )
    return result


def _finding_span_context(findings_by_trace: dict, project_id: str) -> dict:
    """Read only attributed spans that can appear in the bounded reel."""
    wanted = {
        (trace_id, step["span"])
        for trace_id, findings in findings_by_trace.items()
        for step in _omega_findings_to_reel(findings, [])
        if step["span"]
    }
    if not wanted:
        return {}
    span_ids = sorted({span_id for _, span_id in wanted})
    try:
        with get_reader() as reader:
            rows = []
            for offset in range(0, len(span_ids), 128):
                rows.extend(
                    reader.list_by_ids(
                        span_ids[offset : offset + 128],
                        project_id=project_id,
                        include_heavy=False,
                        columns=[
                            "id",
                            "trace_id",
                            "name",
                            "operation_name",
                            "attrs_string",
                            "input",
                            "output",
                        ],
                    )
                )
    except Exception:
        logger.warning("omega_reel_span_context_unavailable", exc_info=True)
        return {}
    return {
        (str(row["trace_id"]), str(row["id"])): row
        for row in rows
        if (str(row["trace_id"]), str(row["id"])) in wanted
    }


def _investigation_reel(
    report: TraceInvestigationReport,
    highlight_terms: list[str] | None = None,
    *,
    selected_receipts: list | None = None,
    selected_findings: list | None = None,
    span_context: dict | None = None,
) -> list[dict]:
    if selected_findings is not None:
        return _omega_findings_to_reel(
            selected_findings,
            highlight_terms or [],
            span_context or {},
            trace_id=str(report.trace_id) if report is not None else None,
        )
    moments = (
        []
        if selected_receipts is not None
        else [
            {
                "kevinified": moment.kevinified,
                "verbatim": moment.verbatim,
                "role": moment.role,
                "span": moment.span_id,
                "status": moment.status,
                "is_failure": moment.is_failure,
            }
            for moment in report.key_moments.all()
            if not moment.deleted
        ]
    )
    if moments:
        return _key_moments_to_reel(moments, highlight_terms=highlight_terms)
    return [
        {
            "label": "RECEIPT",
            "text": _highlight_text(
                _receipt_preview(receipt.excerpt), highlight_terms or [], "error"
            ),
            "span": receipt.span_id,
            "status": "ok",
            "isFailure": False,
            "raw": receipt.excerpt,
            "meta": None,
        }
        for receipt in (
            selected_receipts
            if selected_receipts is not None
            else report.evidence_receipts.all()
        )
        if not receipt.deleted and receipt.excerpt
    ][:8]


def _receipt_preview(excerpt: str) -> str:
    """Keep legacy receipt-only previews unchanged."""
    if excerpt.lstrip().startswith("{") and len(excerpt) > 131_072:
        return "Trace receipt"
    if excerpt.lstrip().startswith("{"):
        try:
            payload = json.loads(excerpt)
        except ValueError:
            pass
        else:
            if isinstance(payload, dict):
                operation = payload.get("name") or payload.get("operation_name")
                kind = payload.get("observation_type")
                parts = [str(value)[:120] for value in (kind, operation) if value]
                return " · ".join(parts) if parts else "Trace receipt"
    return excerpt[:240] + ("…" if len(excerpt) > 240 else "")


def _receipt_operation(excerpt: str) -> str | None:
    if len(excerpt) > 131_072 or not excerpt.lstrip().startswith("{"):
        return None
    try:
        payload = json.loads(excerpt)
    except ValueError:
        return None
    if isinstance(payload, dict):
        operation = payload.get("name") or payload.get("operation_name")
        if isinstance(operation, str):
            return operation[:120]
    return None


def _omega_findings_to_reel(
    findings: list,
    highlight_terms: list[str],
    span_context: dict | None = None,
    *,
    trace_id: str | None = None,
) -> list[dict]:
    steps = []
    for finding, citations in findings:
        direct = citations.get(None, [])
        first = next((e for e in direct if e.excerpt), None)
        steps.append(
            {
                "label": "FINDING",
                "text": _highlight_text(finding.statement, highlight_terms, "error"),
                "span": None,
                "status": "neutral",
                "isFailure": False,
                "raw": first.excerpt if first else None,
                "evidence_id": first.evidence_id if first else None,
                "role": None,
                "meta": None,
            }
        )
        roles = {a.role: a for a in finding.attributions.all() if not a.deleted}
        for role in ("origin", "decisive", "symptom"):
            attribution = roles.get(role)
            if (
                not attribution
                or attribution.status != "supported"
                or not attribution.span_id
            ):
                continue
            receipt = next(
                (
                    e
                    for e in citations.get(role, [])
                    if e.span_id == attribution.span_id and e.excerpt
                ),
                None,
            )
            context = (span_context or {}).get((trace_id, attribution.span_id)) or {}
            operation = context.get("name") or context.get("operation_name")
            if not operation and receipt:
                operation = _receipt_operation(receipt.excerpt)
            attrs = context.get("attrs_string") or {}
            input_value = attrs.get("input.value")
            output_value = attrs.get("output.value")
            if input_value is None and context.get("input") not in (None, "", "null"):
                input_value = context["input"]
            if output_value is None and context.get("output") not in (None, "", "null"):
                output_value = context["output"]
            steps.append(
                {
                    "label": role.upper(),
                    "text": getattr(attribution, "explanation", "")
                    or operation
                    or "Attributed span",
                    "span": attribution.span_id,
                    "status": "neutral",
                    "isFailure": False,
                    "raw": receipt.excerpt if receipt else None,
                    "evidence_id": receipt.evidence_id if receipt else None,
                    "role": role,
                    "operation": operation,
                    "input_preview": input_value[:240]
                    if input_value is not None
                    else None,
                    "output_preview": output_value[:240]
                    if output_value is not None
                    else None,
                    "io_source": "recorded_span" if context else None,
                    "meta": None,
                }
            )
    return steps[:8]


def _highlight_text(text: str, terms: list[str], hl: str) -> object:
    """Wrap matching substrings in ``text`` as rich-text segments.

    Returns the original string when nothing matches (frontend ``RichText``
    component accepts either a plain string or a ``[{t, hl}]`` array).
    """
    if not text or not terms:
        return text

    # Build one case-insensitive regex over all terms, longest first so
    # multi-word phrases (should we ever add them) take priority.
    sorted_terms = sorted({t for t in terms if t}, key=len, reverse=True)
    if not sorted_terms:
        return text
    pattern = re.compile(
        r"\b(" + "|".join(re.escape(t) for t in sorted_terms) + r")\b",
        re.IGNORECASE,
    )

    segments: list[dict] = []
    last = 0
    for m in pattern.finditer(text):
        start, end = m.span()
        if start > last:
            segments.append({"t": text[last:start]})
        segments.append({"t": text[start:end], "hl": hl})
        last = end
    if not segments:
        return text
    if last < len(text):
        segments.append({"t": text[last:]})
    return segments


def _attribute_old_key_moments(
    key_moments: list, trace_id: str, project_id: str
) -> list:
    """Reconstruct span attribution for old scans whose stored key_moments
    predate it. Deterministic (no LLM): re-match the stored quotes against the
    trace's live spans. Hybrid fast-path — new scans already carry ``role`` and
    never reach here. Returns the moments unchanged if EE/spans are unavailable.

    ``project_id`` scopes the span read to the trace's tenant so the ClickHouse
    primary-key prefix prunes the scan.
    """
    from tracer.ee_boundary import attribute_key_moments

    return attribute_key_moments(key_moments, trace_id, project_id)


def _key_moments_to_reel(
    key_moments: list | None,
    highlight_terms: list[str] | None = None,
    hl: str = "error",
    trace_id: str | None = None,
    project_id: str | None = None,
) -> list[dict]:
    """
    Map saved key moments to ReelStep dicts the frontend renders.

    Frontend ReelStep shape: { label, text, span, status, isFailure, raw, meta }.
    New scans carry deterministic span attribution (role/span/status/
    is_failure) → a rich, grounded breadcrumb row. Old scans (no ``role``) are
    enriched at runtime from the live span tree when ``trace_id`` is given;
    only if that's unavailable do we emit the plain flat row (label
    "EVIDENCE"). Either way the FE renders genuine data, never the stub.

    Displayed ``text`` is the kevinified excerpt (readable); ``raw`` is the
    exact verbatim for the expand-to-raw view.
    """
    moments = list(key_moments or [])
    # Hybrid: runtime-reconstruct attribution for old scans only (new scans
    # already have role → zero overhead, no span re-fetch).
    if trace_id and project_id and any(km and not km.get("role") for km in moments):
        moments = _attribute_old_key_moments(moments, trace_id, project_id)

    steps: list[dict] = []
    for km in moments:
        verbatim = (km.get("verbatim") or "").strip()
        kevinified = (km.get("kevinified") or "").strip()
        if not verbatim and not kevinified:
            continue
        display = kevinified or verbatim
        text = _highlight_text(display, highlight_terms or [], hl)
        role = (km.get("role") or "").strip()
        if role:
            steps.append(
                {
                    "label": role,
                    "text": text,
                    "span": km.get("span") or None,
                    "status": km.get("status") or "ok",
                    "isFailure": bool(km.get("is_failure")),
                    "raw": verbatim or display,
                    "meta": None,
                }
            )
        else:
            # Old scan (no attribution) — real flat evidence, not the stub.
            steps.append({"label": "EVIDENCE", "text": text, "meta": None})
    return steps


def _conversation_utterance(attrs: dict, *, last_agent: bool = False) -> str | None:
    """Fallback I/O text for voice conversation roots, which carry a
    flattened transcript (``conversation.transcript.{i}.message.role`` /
    ``.content``) instead of ``input.value``/``output.value``.

    Default: first caller utterance (the call's "input"). With
    ``last_agent=True``: last agent utterance (its "output").
    """
    if not attrs:
        return None
    target_roles = (
        ("assistant", "agent", "bot") if last_agent else ("user", "customer", "caller")
    )
    best_idx: int | None = None
    best_text: str | None = None
    for key, role in attrs.items():
        if not key.startswith("conversation.transcript.") or not key.endswith(
            ".message.role"
        ):
            continue
        if str(role).lower() not in target_roles:
            continue
        try:
            idx = int(key.split(".")[2])
        except (IndexError, ValueError):
            continue
        better = best_idx is None or (idx > best_idx if last_agent else idx < best_idx)
        if better:
            text = attrs.get(f"conversation.transcript.{idx}.message.content")
            if text:
                best_idx, best_text = idx, str(text)
    return best_text


def trace_judge(trace_id: str, project_id: str) -> tuple[str | None, float | None]:
    """The evaluator's reasoning + score for this trace in ``project_id`` — the
    lowest-scoring eval (the one explaining the failure), so the reason and the
    score badge refer to the SAME eval. (None, None) for scanner traces with no
    eval rows, and for a trace with no row ``_project_eval_rows_q`` keeps.
    Powers the eval-cluster I/O panel's judge-reason card.

    The single-trace form of ``_trace_judges_batch``: same rows, same order,
    same one span read."""
    judges = _trace_judges_batch([trace_id], project_id)
    # One trace was asked for, so any entry is its entry.
    return next(iter(judges.values()), (None, None))


def _trace_judges_batch(
    trace_ids: list[str],
    project_id: str,
    judge_q: Q = Q(),
) -> dict[str, tuple[str | None, float | None]]:
    """Batch form of trace_judge — one query for the whole rep-trace page
    instead of one per trace. Lowest-scoring eval matching ``judge_q`` wins
    per trace (the first row seen per trace_id is the explainer).

    Only rows ``_project_eval_rows_q`` keeps for ``project_id`` are candidates,
    and ``judge_q`` narrows them further. The spans of the candidates with no
    eval config are checked in one batched read (``_configless_span_keys``)."""
    if not trace_ids:
        return {}
    rows = list(
        EvalLogger.objects.filter(
            judge_q,
            _SCORED_Q,
            _project_eval_rows_q(project_id),
            trace_id__in=trace_ids,
            deleted=False,
        )
        .exclude(eval_explanation__isnull=True)
        .exclude(eval_explanation="")
        .annotate(_score=EVAL_SCORE_EXPR)
        # NULLS LAST: a scored eval outranks an explanation-only (null-score)
        # eval on every backend, not just Postgres.
        .order_by("trace_id", F("_score").asc(nulls_last=True))
        .values_list(
            "trace_id",
            "observation_span_id",
            "custom_eval_config_id",
            "eval_explanation",
            "_score",
        )
    )
    held = _configless_span_keys(
        project_id,
        [(tid, span_id) for tid, span_id, config_id, *_ in rows if config_id is None],
        caller="feed_trace_judges",
    )
    out: dict[str, tuple[str | None, float | None]] = {}
    for tid, span_id, config_id, explanation, score in rows:
        if config_id is None and (str(tid), str(span_id)) not in held:
            continue
        out.setdefault(str(tid), (explanation, score))
    return out


def _session_judges_batch(
    session_ids: list[str],
    judge_q: Q = Q(),
) -> dict[str, tuple[str | None, float | None]]:
    """Session twin of ``_trace_judges_batch`` — session-target EvalLogger
    rows anchor to trace_session (trace FK NULL), so the per-trace lookup
    never sees them. Keyed by session_id and restricted by ``judge_q``."""
    if not session_ids:
        return {}
    rows = (
        EvalLogger.objects.filter(
            judge_q, _SCORED_Q, trace_session_id__in=session_ids, deleted=False
        )
        .exclude(eval_explanation__isnull=True)
        .exclude(eval_explanation="")
        .annotate(_score=EVAL_SCORE_EXPR)
        # NULLS LAST per trace_judge: scored eval outranks null-score eval.
        .order_by("trace_session_id", F("_score").asc(nulls_last=True))
        .values_list("trace_session_id", "eval_explanation", "_score")
    )
    out: dict[str, tuple[str | None, float | None]] = {}
    for sid, explanation, score in rows:
        out.setdefault(str(sid), (explanation, score))
    return out


def _avg_session_eval_score(
    session_ids: list[str], score_q: Q = _SESSION_EVAL_SCORE_Q
) -> float | None:
    """Average session-target eval score over the given sessions
    (bool counted 0/1 via EVAL_SCORE_EXPR), restricted by ``score_q``."""
    if not session_ids:
        return None
    return EvalLogger.objects.filter(
        score_q,
        _SCORED_Q,
        trace_session_id__in=session_ids,
        target_type=EvalTargetType.SESSION,
    ).aggregate(avg=Avg(EVAL_SCORE_EXPR))["avg"]


def _build_representative_trace(
    trace: "_CHTraceShim",
    has_issues: bool,
    pass_reel: list[dict] | None = None,
    highlight_terms: list[str] | None = None,
    *,
    project_id: str,
    root: CHSpan | None = None,
    totals: tuple[int | None, int | None, int | None] | None = None,
    cost: float | None = None,
    score: float | None = None,
    investigation_report: TraceInvestigationReport | None = None,
    selected_receipts: list | None = None,
    selected_findings: list | None = None,
    span_context: dict | None = None,
    judge: tuple[str | None, float | None] | None = None,
    _prefetched: bool = False,
) -> RepresentativeTrace:
    """Turn a Trace into a RepresentativeTrace dataclass.

    The single-trace fallbacks (root span, eval score, judge, report) read
    only ``project_id`` (the cluster's project); without it they stay None,
    since the same trace id can exist in another project or organization.

    Prefetched values (``root``, ``totals``, ``score``, ``investigation_report``)
    can be supplied by ``_fetch_representative_traces`` to avoid the per-
    trace round-trips. Pass ``_prefetched=True`` to skip the single-trace
    fallbacks even when a prefetched value is missing (i.e. genuine None
    rather than "not provided"). ``cost`` is the recorded trace cost from
    ``_get_trace_costs_batch``; it is never estimated from tokens.

    ``highlight_terms`` should come from ``_cluster_highlight_terms`` — a
    TF-IDF ranking computed once per cluster — so every trace in the same
    cluster lights up the same distinctive words.

    ``project_id`` is the issue's project; the judge fallback reads in it.
    """
    trace_id_str = str(trace.id)

    if not _prefetched and root is None and project_id:
        root = _get_root_span(trace_id_str, project_id)
    if not _prefetched and totals is None:
        totals = _get_trace_totals(trace_id_str)
    latency, prompt_tokens, completion_tokens = totals or (None, None, None)
    if not _prefetched and score is None:
        score = _get_trace_score(trace_id_str, project_id)

    model = root.model if root else None
    input_text = None
    output_text = None
    if root:
        # CHSpan stores typed-string attrs in attrs_string; input.value
        # and output.value are string-valued so they live there. Voice
        # conversation roots have neither — use the transcript instead.
        attrs = root.attrs_string or {}
        input_text = (
            _safe_str(attrs.get("input.value"))
            or _conversation_utterance(attrs)
            or _trace_input_str(trace)
        )
        output_text = (
            _safe_str(attrs.get("output.value"))
            or _conversation_utterance(attrs, last_agent=True)
            or _trace_output_str(trace)
        )
    else:
        input_text = _trace_input_str(trace)
        output_text = _trace_output_str(trace)

    turns = None
    fail_reel: list[dict] = []
    if not _prefetched and investigation_report is None and project_id:
        investigation_report = (
            TraceInvestigationReport.objects.filter(
                project_id=project_id,
                trace_id=trace.id,
                is_current=True,
                deleted=False,
            )
            .prefetch_related("key_moments", "evidence_receipts")
            .first()
        )
    if investigation_report:
        turns = investigation_report.turn_count
        fail_reel = _investigation_reel(
            investigation_report,
            highlight_terms,
            selected_receipts=selected_receipts,
            selected_findings=selected_findings,
            span_context=span_context,
        )

    if judge is None and not _prefetched:
        judge = trace_judge(str(trace.id), project_id)
    judge_reason, judge_score = judge or (None, None)

    return RepresentativeTrace(
        id=str(trace.id),
        status="fail" if has_issues else "pass",
        timestamp=trace.created_at,
        summary=TraceSummary(
            eval_score=score,
            latency_ms=latency,
            turns=turns,
            model=model,
            input_tokens=prompt_tokens,
            output_tokens=completion_tokens,
            cost=cost,
        ),
        evidence=TraceEvidence(
            input=input_text,
            output=output_text,
            fail_reel=fail_reel,
            pass_reel=pass_reel or [],
            judge_reason=judge_reason,
            score=judge_score if judge_score is not None else score,
        ),
    )


def _fetch_success_trace_pass_reel(
    cluster_id: str, project_id: str | None = None
) -> list[dict]:
    """
    Build the "Working Trace" reel from the cluster's success trace.

    Success traces are matched via KNN on ClickHouse root-input embeddings —
    they are clean traces with similar inputs that may never have an investigation,
    so key moments are usually empty. Fall back to the trace's
    own root input + output (+ key_moments if they exist) so the reel always
    has something useful to show.
    """
    cluster_qs = _cluster_qs_for_access(cluster_id)
    if project_id is not None:
        cluster_qs = cluster_qs.filter(project_id=project_id)
    cluster = cluster_qs.first()
    if not cluster or not cluster.success_trace_id:
        return []

    success_id = str(cluster.success_trace_id)
    steps: list[dict] = []

    # 1. User input/output from the CH root span — the sole source post-cutover.
    root = _get_root_span(success_id, str(cluster.project_id))
    input_text = None
    output_text = None
    if root:
        # CHSpan typed-Map string-valued attrs live in attrs_string; fall back
        # to the raw span payload when the typed attr is absent.
        attrs = root.attrs_string or {}
        input_text = attrs.get("input.value")
        output_text = attrs.get("output.value")
        if input_text is None and root.input is not None:
            input_text = _safe_str(root.input)
        if output_text is None and root.output is not None:
            output_text = _safe_str(root.output)

    if input_text:
        steps.append({"label": "USER INPUT", "text": input_text, "meta": None})

    # 2. Any saved investigation evidence (often empty for clean traces).
    report = _get_investigation_reports_batch(
        [success_id], str(cluster.project_id)
    ).get(success_id)
    if report:
        steps.extend(_investigation_reel(report))

    # 3. Final successful output
    if output_text:
        steps.append({"label": "CORRECT OUTPUT", "text": output_text, "meta": None})

    return steps


def _fetch_representative_traces(
    cluster_id: str,
    project_id: str,
    limit: int | None = None,
    *,
    pass_reel: list[dict] | None = None,
    highlight_terms: list[str] | None = None,
    score_q: Q = _SPAN_EVAL_SCORE_Q,
    judge_q: Q = Q(),
) -> list[RepresentativeTrace]:
    """
    Failing traces in the cluster (Overview tab's "Traces affected" list).

    When ``limit`` is None (default), returns all traces. The frontend can
    pass a limit via query param if it wants pagination.

    Each failing trace is augmented with the cluster's success_trace key_moments
    as its ``pass_reel`` so the "Working Trace" toggle has data to display.

    TF-IDF-distinctive highlight terms are computed once for the cluster and
    reused across every rep trace — this keeps highlighting consistent
    (all traces light up the same "distinctive" words) and avoids re-fitting
    the vectorizer per trace.

    The success trace itself is NOT added to this list — it's surfaced via
    FeedDetailCore.success_trace for future comparison features.
    """
    if pass_reel is None:
        pass_reel = _fetch_success_trace_pass_reel(cluster_id, project_id)
    if highlight_terms is None:
        highlight_terms = _cluster_highlight_terms(cluster_id, project_id)

    qs = (
        _members_with_occurrence_time()
        .filter(cluster__cluster_id=cluster_id, cluster__project_id=project_id)
        # Only raw ``trace_id``/``trace_session_id`` are read below; member
        # traces hydrate from CH via ``_resolve_member_traces``.
        .order_by("-occurrence_at")
    )
    session_by_trace: dict[str, str] = {}
    is_omega = _is_omega_group(cluster_id, project_id)
    if is_omega:
        # Group by trace in SQL before LIMIT. A trace may have 100 findings;
        # bounded over-fetch of membership rows cannot fill a trace page.
        distinct_traces = (
            qs.filter(trace_id__isnull=False)
            .order_by()
            .values("trace_id")
            .annotate(latest=Max("occurrence_at"))
            .order_by("-latest", "trace_id")
        )
        if limit is not None:
            distinct_traces = distinct_traces[:limit]
        ordered_ids = [str(row["trace_id"]) for row in distinct_traces]
    else:
        # Preserve session/span eval representation and ordering.
        ect_rows = list(qs[: limit * 3] if limit else qs)
        member_session_ids = [
            str(e.trace_session_id)
            for e in ect_rows
            if e.trace_session_id and not e.trace_id
        ]
        rep_map = _session_rep_trace_map(member_session_ids, project_id)
        ordered_ids = []
        seen_ids: set = set()
        for ect in ect_rows:
            if ect.trace_id:
                tid = str(ect.trace_id)
            elif ect.trace_session_id:
                tid = rep_map.get(str(ect.trace_session_id))
                if not tid:
                    continue
                session_by_trace[tid] = str(ect.trace_session_id)
            else:
                continue
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            ordered_ids.append(tid)
            if limit and len(ordered_ids) >= limit:
                break

    # PG Trace where it exists, else CH-backed shim (post-cutover CH-only traces).
    traces_by_id = _resolve_member_traces(
        ordered_ids, project_id, include_unavailable=is_omega
    )
    deduped = [traces_by_id[t] for t in ordered_ids if t in traces_by_id]
    if not deduped:
        return []

    trace_ids = [str(t.id) for t in deduped]
    roots = _get_root_spans_batch(trace_ids, project_id)
    totals = _get_trace_totals_batch(trace_ids, project_id)
    # Same recorded cost as the Traces tab; a trace without spans stays null.
    costs = _get_trace_costs_batch(
        [tid for tid in trace_ids if tid in totals], project_id
    )
    scores = _get_trace_scores_batch(trace_ids, project_id, score_q)
    reports = _get_investigation_reports_batch(trace_ids, project_id)
    findings_by_trace = (
        _cluster_findings_by_trace(cluster_id, project_id, trace_ids)
        if is_omega
        else None
    )
    span_context = (
        _finding_span_context(findings_by_trace, project_id)
        if findings_by_trace is not None
        else {}
    )
    judges = _trace_judges_batch(trace_ids, project_id, judge_q)
    session_judges = _session_judges_batch(list(session_by_trace.values()), judge_q)

    def _judge_for(tid: str) -> tuple[str | None, float | None] | None:
        sid = session_by_trace.get(tid)
        if sid and sid in session_judges:
            return session_judges[sid]
        return judges.get(tid)

    def _score_for(tid: str) -> float | None:
        score = scores.get(tid)
        if score is None and tid in session_by_trace:
            judge = session_judges.get(session_by_trace[tid])
            score = judge[1] if judge else None
        return score

    return [
        _build_representative_trace(
            trace,
            has_issues=True,
            pass_reel=pass_reel,
            highlight_terms=highlight_terms,
            project_id=project_id,
            root=roots.get(str(trace.id)),
            totals=totals.get(str(trace.id)),
            cost=costs.get(str(trace.id)),
            score=_score_for(str(trace.id)),
            investigation_report=reports.get(str(trace.id)),
            selected_findings=(
                findings_by_trace.get(str(trace.id), [])
                if findings_by_trace is not None
                else None
            ),
            span_context={
                span_id: row
                for (tid, span_id), row in span_context.items()
                if tid == str(trace.id)
            },
            judge=_judge_for(str(trace.id)),
            _prefetched=True,
        )
        for trace in deduped
    ]


def _cluster_qs_for_access(
    cluster_id: str, project_ids: list[str] | None = None
) -> QuerySet:
    qs = (
        TraceErrorGroup.objects.filter(
            cluster_id=cluster_id, deleted=False, target_type="error_feed"
        )
        .exclude(issue_state__dirty=True)
        .exclude(issue_state__retired=True)
    )
    if project_ids is not None:
        qs = qs.filter(project_id__in=project_ids)
    return qs


def get_overview(
    cluster_id: str,
    project_ids: list[str] | None = None,
    *,
    rep_limit: int = 20,
) -> OverviewResponse | None:
    """Full Overview tab payload for a cluster.

    ``rep_limit`` caps the representative-trace cards — full membership
    lives in the Traces tab, which paginates properly. Building a card is
    the expensive part (CH root span + totals + judges per trace), so
    shipping all members made big clusters crawl.
    """
    cluster = _cluster_qs_for_access(cluster_id, project_ids).first()
    if not cluster:
        return None
    project_id = str(cluster.project_id)

    member_total = (
        _current_memberships()
        .filter(cluster__cluster_id=cluster_id, cluster__project_id=project_id)
        .aggregate(c=Count(Coalesce("trace_id", "trace_session_id"), distinct=True))[
            "c"
        ]
    )

    pass_reel = _fetch_success_trace_pass_reel(cluster_id, project_id)
    highlight_terms = _cluster_highlight_terms(cluster_id, project_id)

    # An eval issue is scored and explained by its own evaluator; scanner
    # issues keep the trace-wide judge and the span score average.
    judge_q = _cluster_judge_q(cluster)

    return OverviewResponse(
        events_over_time=_fetch_events_over_time(cluster_id, project_id=project_id),
        pattern_summary=_fetch_pattern_summary(cluster_id, project_id),
        representative_traces=_fetch_representative_traces(
            cluster_id,
            project_id,
            limit=rep_limit,
            pass_reel=pass_reel,
            highlight_terms=highlight_terms,
            score_q=judge_q or _cluster_eval_score_q(cluster),
            judge_q=judge_q,
        ),
        representative_total=member_total or 0,
    )


# ---------------------------------------------------------------------------
# Traces tab endpoint
# ---------------------------------------------------------------------------


def _percentile(values: list[int], pct: float) -> int:
    """Simple percentile (no numpy dep). pct in [0, 100]."""
    if not values:
        return 0
    values = sorted(values)
    k = (len(values) - 1) * pct / 100
    lo = int(k)
    hi = min(lo + 1, len(values) - 1)
    if lo == hi:
        return values[lo]
    return int(values[lo] + (values[hi] - values[lo]) * (k - lo))


def _fetch_traces_aggregates(
    cluster_id: str,
    project_id: str,
    *,
    score_q: Q = _SPAN_EVAL_SCORE_Q,
    session_score_q: Q = _SESSION_EVAL_SCORE_Q,
) -> TracesAggregates:
    """Compute per-cluster aggregates for the Traces tab stat bar.

    ``avg_score`` and ``avg_turns`` are ``None`` when nothing was measured, so
    the UI can show "no data" instead of a fake zero.
    """
    member_trace_ids, member_session_ids = _cluster_member_ids(cluster_id, project_id)
    trace_ids = list(member_trace_ids)
    if member_session_ids:
        trace_ids.extend(
            _session_rep_trace_map(member_session_ids, project_id).values()
        )
    if not trace_ids:
        return TracesAggregates()

    total_traces = len(set(trace_ids))

    has_issues_map = dict(
        TraceInvestigationReport.objects.filter(
            project_id=project_id,
            trace_id__in=trace_ids,
            is_current=True,
            deleted=False,
        ).values_list("trace_id", "has_issues")
    )
    failing = sum(1 for v in has_issues_map.values() if v is True)
    passing = sum(1 for v in has_issues_map.values() if v is False)

    # Session clusters have no span evals on their member traces — their
    # score lives on the session-target rows instead.
    avg_score = _avg_eval_score(trace_ids, project_id, score_q)
    if avg_score is None and member_session_ids:
        avg_score = _avg_session_eval_score(member_session_ids, session_score_q)

    # Latency percentiles: sum(latency_ms) per trace via CH batch helper.
    totals_by_trace = _get_trace_totals_batch(trace_ids, project_id)
    per_trace_latency: list[int] = [
        t[0] for t in totals_by_trace.values() if t[0] is not None
    ]

    p50 = _percentile(per_trace_latency, 50)
    p95 = _percentile(per_trace_latency, 95)

    turn_counts = list(
        TraceInvestigationReport.objects.filter(
            project_id=project_id,
            trace_id__in=trace_ids,
            is_current=True,
            deleted=False,
            turn_count__isnull=False,
        ).values_list("turn_count", flat=True)
    )
    avg_turns = round(statistics.fmean(turn_counts), 2) if turn_counts else None

    return TracesAggregates(
        total_traces=total_traces,
        failing_traces=failing,
        passing_traces=passing,
        avg_score=round(avg_score, 4) if avg_score is not None else None,
        p50_latency=p50,
        p95_latency=p95,
        avg_turns=avg_turns,
    )


def _get_trace_costs_batch(
    trace_ids: list[str], project_id: str
) -> dict[str, float | None]:
    """Recorded whole-trace cost; unknown billable coverage stays null.

    Read only the current page. Use the same nonadditive/repeated-summary
    rules as Observe trace rollups, without repricing or rounding span costs.
    """
    if not trace_ids:
        return {}
    with get_reader() as reader:
        spans = reader.list_by_trace_ids(
            trace_ids, project_id=project_id, include_heavy=False
        )

    # Only candidate wrappers need children; do not scan the trace per span.
    summary_children = {
        (span.trace_id, span.id): []
        for span in spans
        if span.name == SUMMARY_NAME and span.observation_type != "llm"
    }
    if summary_children:
        for span in spans:
            children = summary_children.get((span.trace_id, span.parent_span_id))
            if children is not None:
                children.append(vars(span))

    costs: dict[str, float | None] = {}
    for span in spans:
        tid = str(span.trace_id)
        costs.setdefault(tid, 0.0)
        attrs = span.attrs_string or {}
        if attrs.get("fi.usage.contribution") == "none" or is_repeated_usage_summary(
            vars(span), summary_children.get((span.trace_id, span.id), [])
        ):
            continue
        # Unknown tokenless activity is not an unpriced billable request.
        has_usage = (
            (span.total_tokens or 0) > 0
            or (span.prompt_tokens or 0) > 0
            or (span.completion_tokens or 0) > 0
            or span.observation_type == "llm"
            or attrs.get("fi.usage.scope") == "turn"
        )
        if has_usage and (span.cost is None or attrs.get("fi.cost.kind") == "unknown"):
            costs[tid] = None
        elif costs[tid] is not None:
            costs[tid] += span.cost or 0.0
    return costs


def _fetch_trace_rows(
    cluster_id: str,
    project_id: str,
    limit: int,
    offset: int,
    *,
    score_q: Q = _SPAN_EVAL_SCORE_Q,
    session_score_q: Q = Q(),
) -> tuple[list[TracesListRow], int]:
    """Paginated list of traces in the cluster for the AG Grid."""
    base = (
        _members_with_occurrence_time()
        .filter(cluster__cluster_id=cluster_id, cluster__project_id=project_id)
        # Raw ``trace_id``/``trace_session_id`` only; traces hydrate from CH.
        .order_by("-occurrence_at")
    )
    session_by_trace: dict[str, str] = {}
    if _is_omega_group(cluster_id, project_id):
        distinct_traces = (
            base.filter(trace_id__isnull=False)
            .order_by()
            .values("trace_id")
            .annotate(latest=Max("occurrence_at"))
            .order_by("-latest", "trace_id")
        )
        total = distinct_traces.count()
        page_trace_ids = [
            str(row["trace_id"]) for row in distinct_traces[offset : offset + limit]
        ]
    else:
        # Eval results can repeat a trace; page the same distinct units we count.
        # A trace takes precedence over a session, and provenance-only rows
        # (neither target set) must not consume a pagination slot.
        distinct_members = (
            base.exclude(trace_id__isnull=True, trace_session_id__isnull=True)
            .order_by()
            .annotate(
                member_session_id=Case(
                    When(trace_id__isnull=True, then=F("trace_session_id")),
                    default=None,
                )
            )
            .values("trace_id", "member_session_id")
            .annotate(latest=Max("occurrence_at"))
            .order_by("-latest", "trace_id", "member_session_id")
        )
        total = distinct_members.count()
        page_members = list(distinct_members[offset : offset + limit])
        page_session_ids = [
            str(member["member_session_id"])
            for member in page_members
            if member["member_session_id"]
        ]
        rep_map = _session_rep_trace_map(page_session_ids, project_id)
        page_trace_ids = []
        seen: set = set()
        for member in page_members:
            if member["trace_id"]:
                tid = str(member["trace_id"])
            elif member["member_session_id"]:
                tid = rep_map.get(str(member["member_session_id"]))
                if not tid:
                    continue
                session_by_trace[tid] = str(member["member_session_id"])
            else:
                continue
            if tid in seen:
                continue
            seen.add(tid)
            page_trace_ids.append(tid)

    # PG Trace where it exists, else CH-backed shim (post-cutover CH-only traces).
    traces_by_id = _resolve_member_traces(
        page_trace_ids,
        project_id,
        include_unavailable=_is_omega_group(cluster_id, project_id),
    )
    page_traces = [traces_by_id[t] for t in page_trace_ids if t in traces_by_id]
    if not page_traces:
        return [], total

    page_trace_ids = [str(t.id) for t in page_traces]
    session_judges = _session_judges_batch(
        list(session_by_trace.values()), session_score_q
    )

    # Pre-batch CH/PG lookups: one round-trip each.
    totals_by_trace = _get_trace_totals_batch(page_trace_ids, project_id)
    # An absent aggregate key means CH found no spans, not zero token usage.
    # Keep unavailable rows null without another read; tokenless prices still read.
    costs_by_trace = _get_trace_costs_batch(
        [tid for tid in page_trace_ids if tid in totals_by_trace], project_id
    )
    scores_by_trace = _get_trace_scores_batch(page_trace_ids, project_id, score_q)
    roots_by_trace = _get_root_spans_batch(page_trace_ids, project_id)
    reports_by_trace = _get_investigation_reports_batch(page_trace_ids, project_id)

    rows: list[TracesListRow] = []
    for trace in page_traces:
        tid = str(trace.id)

        latency, prompt, completion = totals_by_trace.get(tid, (None, None, None))
        tokens = (prompt or 0) + (completion or 0)
        score = scores_by_trace.get(tid)
        if score is None and tid in session_by_trace:
            judge = session_judges.get(session_by_trace[tid])
            score = judge[1] if judge else None
        root = roots_by_trace.get(tid)

        input_text = None
        if root:
            # CHSpan typed-Map string attrs live in attrs_string. Voice
            # conversation roots: fall back to the first caller utterance.
            attrs = root.attrs_string or {}
            input_text = attrs.get("input.value") or _conversation_utterance(attrs)
        if not input_text:
            input_text = _trace_input_str(trace)

        turns = None
        report = reports_by_trace.get(tid)
        if report:
            turns = report.turn_count

        rows.append(
            TracesListRow(
                id=tid,
                input=input_text,
                timestamp=trace.created_at,
                latency_ms=latency,
                tokens=tokens if tokens else None,
                cost=costs_by_trace.get(tid),
                score=score,
                turns=turns,
            )
        )

    return rows, total


def get_traces_tab(
    cluster_id: str,
    project_ids: list[str] | None = None,
    limit: int = 50,
    offset: int = 0,
) -> TracesTabResponse | None:
    """Full Traces tab payload."""
    cluster = _cluster_qs_for_access(cluster_id, project_ids).first()
    if not cluster:
        return None

    project_id = str(cluster.project_id)
    score_q = _cluster_eval_score_q(cluster)
    session_score_q = _cluster_session_score_q(cluster)
    aggregates = _fetch_traces_aggregates(
        cluster_id, project_id, score_q=score_q, session_score_q=session_score_q
    )
    rows, total = _fetch_trace_rows(
        cluster_id,
        project_id,
        limit=limit,
        offset=offset,
        score_q=score_q,
        session_score_q=session_score_q,
    )
    return TracesTabResponse(aggregates=aggregates, traces=rows, total=total)


# ---------------------------------------------------------------------------
# Trends tab endpoint
# ---------------------------------------------------------------------------


def _member_ids_in_window(
    cluster_id: str,
    since: datetime,
    until: datetime | None = None,
    *,
    project_id: str | None = None,
) -> tuple[list[str], list[str]]:
    """(trace_ids, session_ids) with current occurrences in a window."""
    qs = _members_with_occurrence_time().filter(
        cluster__cluster_id=cluster_id, occurrence_at__gte=since
    )
    if project_id is not None:
        qs = qs.filter(cluster__project_id=project_id)
    if until is not None:
        qs = qs.filter(occurrence_at__lt=until)
    rows = qs.values_list("trace_id", "trace_session_id")
    trace_ids = [str(t) for t, _ in rows if t]
    session_ids = [str(s) for t, s in rows if s and not t]
    return trace_ids, session_ids


def _users_affected_in_window(
    trace_ids: list[str], project_id: str | None = None
) -> int:
    """Distinct end_user_id across the given traces. ``project_id`` (single
    tenant) pins the CH read so its FINAL scan prunes by primary-key prefix."""
    if not trace_ids:
        return 0
    with get_reader() as reader:
        users_by_trace = reader.distinct_end_users_by_trace_ids(
            [str(t) for t in trace_ids], [project_id] if project_id else None
        )
    all_users: set = set()
    for users in users_by_trace.values():
        all_users.update(users)
    return len(all_users)


def _avg_eval_score(
    trace_ids: list[str], project_id: str, score_q: Q = _SPAN_EVAL_SCORE_Q
) -> float | None:
    """Average eval score over a list of traces; ``None`` when nothing scored.

    Uses EVAL_SCORE_EXPR so bool-only eval clusters (sim/voice) don't
    silently return 0 when output_bool is the only populated column.

    A trace id can be held by projects of several organizations, so only the
    rows ``_project_eval_rows_q`` keeps for ``project_id`` count, as in
    ``_get_trace_scores_batch``; with no ``project_id`` none does (FAIL
    CLOSED). Rows with one of the project's eval configs are summed and
    counted in one Postgres aggregate. Rows with no config come back as one
    (sum, count) per scored (trace, span) and count only after the one span
    read (``_configless_span_keys``), so the average is finished here.
    """
    if not trace_ids or not project_id:
        return None
    scored_rows = EvalLogger.objects.filter(score_q, _SCORED_Q, trace_id__in=trace_ids)
    own = scored_rows.filter(custom_eval_config__project_id=project_id).aggregate(
        total=Sum(EVAL_SCORE_EXPR), scored=Count(EVAL_SCORE_EXPR)
    )
    total, scored = own["total"] or 0.0, own["scored"] or 0
    plain = list(
        scored_rows.filter(custom_eval_config__isnull=True)
        .order_by()
        .values("trace_id", "observation_span_id")
        .annotate(total=Sum(EVAL_SCORE_EXPR), scored=Count(EVAL_SCORE_EXPR))
        .filter(scored__gt=0)
    )
    held = _configless_span_keys(
        project_id,
        [(r["trace_id"], r["observation_span_id"]) for r in plain],
        caller="feed_avg_eval_score",
    )
    for r in plain:
        if (str(r["trace_id"]), str(r["observation_span_id"])) in held:
            total += r["total"]
            scored += r["scored"]
    # A real 0.0 average is a score; only an empty count is no data.
    return total / scored if scored else None


def _project_scope_total(
    project_id: str, source: str, start, end=None, *, omega: bool = False
) -> int:
    """Total project-wide events in a window, matched to the cluster's source.

    Scanner clusters: scanner ran on every trace, so denominator = scanner runs.
    Eval clusters: the scanner may not have run at all (e.g. sim/voice
    projects), so denominator = trace rows in the project window.
    """
    if source == ClusterSource.EVAL:
        # Denominator = distinct traces in the window. The PG ``Trace`` table is
        # gone, so count distinct CH root traces over the same arrival-time window.
        # This is an intentional ``created_at`` exception: the numerator is
        # ErrorClusterTraces.created_at (when membership joined the cluster), so
        # switching only this denominator to event time makes late/backfilled
        # traces produce an invalid rate. Normal trace/list/graph product windows
        # use indexed ``start_time`` instead.
        with get_reader() as reader:
            if end is not None:
                return reader.count_with_filters(
                    project_id=str(project_id),
                    created_at_half_open_range=(start, end),
                    roots_only=True,
                )
            return reader.count_with_filters(
                project_id=str(project_id),
                created_at_gte=start,
                roots_only=True,
            )
    qs = TraceInvestigationReport.objects.filter(
        project_id=project_id,
        is_current=True,
        deleted=False,
        recorded_at__gte=start,
    )
    if omega:
        qs = qs.filter(
            source=TraceInvestigationSource.OMEGA,
            execution_status="completed",
        )
    if end is not None:
        qs = qs.filter(recorded_at__lt=end)
    return qs.count()


def _fetch_trend_metrics(
    cluster_id: str, project_id: str, days: int
) -> list[TrendMetric]:
    """Build the 3 KPI cards — current vs previous window."""
    cluster = _cluster_qs_for_access(cluster_id).filter(project_id=project_id).first()
    cluster_source = cluster.source if cluster else ClusterSource.SCANNER
    omega = _is_omega_group(cluster_id, project_id)

    now = timezone.now()
    window = timedelta(days=days)
    cur_start = now - window
    prev_start = cur_start - window

    cur_trace_members, cur_sessions = _member_ids_in_window(
        cluster_id, cur_start, project_id=project_id
    )
    prev_trace_members, prev_sessions = _member_ids_in_window(
        cluster_id, prev_start, cur_start, project_id=project_id
    )
    cur_traces = cur_trace_members + list(
        _session_rep_trace_map(cur_sessions, project_id).values()
    )
    prev_traces = prev_trace_members + list(
        _session_rep_trace_map(prev_sessions, project_id).values()
    )

    cur_total = _project_scope_total(project_id, cluster_source, cur_start, omega=omega)
    prev_total = _project_scope_total(
        project_id, cluster_source, prev_start, cur_start, omega=omega
    )

    # Eval rates use distinct project traces as their denominator, not eval rows.
    # Keep raw membership occurrences intact for the other metrics.
    use_distinct_traces = omega or cluster_source == ClusterSource.EVAL
    cur_numerator = len(set(cur_traces)) if use_distinct_traces else len(cur_traces)
    prev_numerator = len(set(prev_traces)) if use_distinct_traces else len(prev_traces)
    cur_err_rate = (100.0 * cur_numerator / cur_total) if cur_total else 0.0
    prev_err_rate = (100.0 * prev_numerator / prev_total) if prev_total else 0.0

    # Session clusters score on session-target eval rows, not span evals. A real
    # 0.0 average is a score, so fall back only on None.
    score_q = _cluster_eval_score_q(cluster)
    session_score_q = _cluster_session_score_q(cluster)

    def _window_score(traces: list[str], sessions: list[str]) -> float | None:
        score = _avg_eval_score(traces, project_id, score_q)
        if score is None:
            return _avg_session_eval_score(sessions, session_score_q)
        return score

    cur_score = _window_score(cur_traces, cur_sessions)
    prev_score = _window_score(prev_traces, prev_sessions)

    cur_users = _users_affected_in_window(cur_traces, project_id)
    prev_users = _users_affected_in_window(prev_traces, project_id)

    return [
        TrendMetric(
            label="Error rate",
            value=f"{round(cur_err_rate)}%",
            delta=round(cur_err_rate - prev_err_rate, 1),
            unit="%",
        ),
        TrendMetric(
            label="Avg eval score",
            value=f"{cur_score:.2f}" if cur_score is not None else _NO_DATA,
            delta=(
                round(cur_score - prev_score, 2)
                if cur_score is not None and prev_score is not None
                else 0.0
            ),
        ),
        TrendMetric(
            label="Affected users",
            value=str(cur_users),
            delta=float(cur_users - prev_users),
        ),
    ]


def _users_by_day(cluster_id: str, project_id: str | None, since: datetime) -> dict:
    """{day: distinct end users} across the cluster's occurrences since ``since``."""
    # Distinct end users affected per day (via the cluster's traces).
    # Was: ObservationSpan.filter(
    #          trace__error_cluster_traces__cluster__cluster_id=,
    #          trace__error_cluster_traces__created_at__gte=since,
    #          end_user__isnull=False
    #      ).annotate(bucket=TruncDate("trace__...__created_at"))
    #       .values("bucket").annotate(users=Count("end_user_id", distinct=True))
    # Cross-store: ECT (PG) gives us the (trace_id, bucket-day) pairs in
    # the window, then CH list_by_trace_ids gets the spans + end_user_ids,
    # then we group end_user_id by bucket in Python.
    #
    # A trace can have several current findings. Each occurrence uses its
    # source-aware timestamp (report time for Omega, junction time otherwise),
    # while affected users are distinct within each day bucket.
    users_by_day: dict[object, set] = {}
    members = _members_with_occurrence_time().filter(
        cluster__cluster_id=cluster_id, occurrence_at__gte=since
    )
    if project_id is not None:
        members = members.filter(cluster__project_id=project_id)
    ect_rows_in_window = list(
        members.values_list("trace_id", "trace_session_id", "occurrence_at")
    )
    if ect_rows_in_window:
        # trace_id → list of bucket-dates (one ECT row may pair a trace
        # with multiple buckets; that's preserved 1:1 in the legacy join).
        # Use timezone.localtime to match Django's TruncDate semantics
        # (which converts to the active timezone before truncating —
        # otherwise UTC-side .date() can disagree with the callers' TruncDate
        # bucket keys, breaking their day-bucket union).
        # Session members resolve to their session's rep trace first.
        window_session_ids = [str(s) for t, s, _ in ect_rows_in_window if s and not t]
        rep_map = _session_rep_trace_map(window_session_ids, project_id)
        buckets_by_trace: dict[str, list] = {}
        for tid, sid, ect_created in ect_rows_in_window:
            if not ect_created:
                continue
            effective_tid = str(tid) if tid else rep_map.get(str(sid or ""))
            if not effective_tid:
                continue
            buckets_by_trace.setdefault(effective_tid, []).append(
                timezone.localtime(ect_created).date()
            )

        with get_reader() as reader:
            users_by_trace = reader.distinct_end_users_by_trace_ids(
                list(buckets_by_trace.keys()), [project_id] if project_id else None
            )

        for tid, user_ids in users_by_trace.items():
            buckets = buckets_by_trace.get(str(tid))
            if not buckets:
                continue
            for uid in user_ids:
                for bucket in buckets:
                    users_by_day.setdefault(bucket, set()).add(uid)

    return {bucket: len(users) for bucket, users in users_by_day.items()}


def _fetch_events_over_time_with_passing(
    cluster_id: str, project_id: str, days: int
) -> list[EventsOverTimePoint]:
    """Daily bucket: cluster errors + project-wide passing + users."""
    since = timezone.now() - timedelta(days=days)

    err_rows = (
        _members_with_occurrence_time()
        .filter(
            cluster__cluster_id=cluster_id,
            cluster__project_id=project_id,
            occurrence_at__gte=since,
        )
        .annotate(bucket=TruncDate("occurrence_at"))
        .values("bucket")
        .annotate(errors=Count("id"))
    )
    errors_by_day: dict = {row["bucket"]: row["errors"] for row in err_rows}
    users_by_day = _users_by_day(cluster_id, project_id, since)

    # Project-wide passing investigations per day — context for
    # the dual-axis chart
    passing_qs = TraceInvestigationReport.objects.filter(
        project_id=project_id,
        has_issues=False,
        is_current=True,
        deleted=False,
        recorded_at__gte=since,
    )
    if _is_omega_group(cluster_id, project_id):
        passing_qs = passing_qs.filter(
            source=TraceInvestigationSource.OMEGA,
            execution_status="completed",
            outcome="success",
        )
    pass_rows = (
        passing_qs.annotate(bucket=TruncDate("recorded_at"))
        .values("bucket")
        .annotate(passing=Count("id"))
    )
    passing_by_day: dict = {row["bucket"]: row["passing"] for row in pass_rows}

    # Union of all days that have any data
    all_days = sorted(set(errors_by_day) | set(users_by_day) | set(passing_by_day))
    return [
        EventsOverTimePoint(
            date=d.isoformat() if d else "",
            errors=errors_by_day.get(d, 0),
            passing=passing_by_day.get(d, 0),
            users=users_by_day.get(d, 0),
        )
        for d in all_days
    ]


def _fetch_score_trends(
    cluster: TraceErrorGroup,
    days: int,
    max_labels: int = 4,
    *,
    project_id: str,
) -> list[ScoreTrend]:
    """Per-CustomEvalConfig.name score sparkline over the last ``days``.

    Reads members that fall in the window, scored by ``_cluster_eval_score_q``.
    Only non-deleted eval rows created in the same window contribute. Splits
    the window in half: first half = prev, second half = current. Daily
    sparkline is average ``output_float`` per day over the full window.

    A trace id can be held by projects of several organizations, so a row on a
    trace counts only when its eval config is one of ``project_id``'s own. Every
    config belongs to exactly one project, and this read keeps config rows
    only, so the config's project decides it in the same Postgres query, with
    no span read. Session rows are unchanged: a session id is one project's.
    With no ``project_id`` no row is kept (FAIL CLOSED).
    """
    if not project_id:
        return []
    now = timezone.now()
    since = now - timedelta(days=days)
    midpoint = now - timedelta(days=days / 2)
    member_trace_ids, member_session_ids = _member_ids_in_window(
        cluster.cluster_id, since, project_id=project_id
    )
    if not member_trace_ids and not member_session_ids:
        return []

    # Trace and span members score by the issue's own eval, on the project's
    # own eval configs; session members' eval rows anchor to trace_session,
    # not trace.
    member_q = Q(
        trace_id__in=member_trace_ids,
        custom_eval_config__project_id=project_id,
    )
    member_q &= _cluster_eval_score_q(cluster)
    if member_session_ids:
        member_q |= Q(trace_session_id__in=member_session_ids)

    # Only the issue's own project's eval rows (see ``_project_eval_rows``).
    rows = list(
        EvalLogger.objects.filter(
            member_q,
            _SCORED_Q,
            created_at__gte=since,
            deleted=False,
            custom_eval_config__isnull=False,
        )
        .annotate(day=TruncDate("created_at"), score=EVAL_SCORE_EXPR)
        .filter(score__isnull=False)
        .values("day", "custom_eval_config__name", "score", "created_at")
    )
    if not rows:
        return []

    # Group: {label: {day: [scores...], "_prev": [...], "_cur": [...]}}.
    # Score coercion (float vs bool) is done in SQL via EVAL_SCORE_EXPR so the
    # sparkline tracks pass-rate for sim/voice projects too.
    groups: dict = {}
    for r in rows:
        score = r["score"]
        label = r["custom_eval_config__name"] or "Unnamed eval"
        g = groups.setdefault(label, {"days": {}, "prev": [], "cur": [], "count": 0})
        g["days"].setdefault(r["day"], []).append(score)
        if r["created_at"] >= midpoint:
            g["cur"].append(score)
        else:
            g["prev"].append(score)
        g["count"] += 1

    # Keep top N labels by sample count so we don't overwhelm the UI
    top_labels = sorted(groups.items(), key=lambda kv: kv[1]["count"], reverse=True)[
        :max_labels
    ]

    result: list[ScoreTrend] = []
    for label, g in top_labels:
        daily = [
            (day, statistics.fmean(scores)) for day, scores in sorted(g["days"].items())
        ]
        sparkline = [round(v, 4) for _, v in daily]
        cur_avg = (
            statistics.fmean(g["cur"])
            if g["cur"]
            else (sparkline[-1] if sparkline else 0.0)
        )
        prev_avg = (
            statistics.fmean(g["prev"])
            if g["prev"]
            else (sparkline[0] if sparkline else 0.0)
        )
        result.append(
            ScoreTrend(
                label=label,
                current=round(cur_avg, 4),
                prev=round(prev_avg, 4),
                sparkline=sparkline,
            )
        )
    return result


def _fetch_activity_heatmap(
    cluster_id: str, days: int = 30, project_id: str | None = None
) -> list[list[HeatmapCell]]:
    """Build a 7×24 grid (day 0=Sun … 6=Sat) of cluster-error counts."""
    since = timezone.now() - timedelta(days=days)
    members = _members_with_occurrence_time().filter(
        cluster__cluster_id=cluster_id, occurrence_at__gte=since
    )
    if project_id is not None:
        members = members.filter(cluster__project_id=project_id)
    rows = members.values_list("occurrence_at", flat=True)

    counts: dict = {}
    for ts in rows:
        if ts is None:
            continue
        # Python: Monday=0..Sunday=6 → remap to Sun=0..Sat=6
        day = (ts.weekday() + 1) % 7
        hour = ts.hour
        counts[(day, hour)] = counts.get((day, hour), 0) + 1

    return [
        [HeatmapCell(day=d, hour=h, value=counts.get((d, h), 0)) for h in range(24)]
        for d in range(7)
    ]


def get_trends_tab(
    cluster_id: str, project_ids: list[str] | None = None, days: int = 14
) -> TrendsTabResponse | None:
    """Full Trends tab payload."""
    cluster = _cluster_qs_for_access(cluster_id, project_ids).first()
    if not cluster:
        return None
    project_id = str(cluster.project_id)

    return TrendsTabResponse(
        metrics=_fetch_trend_metrics(cluster_id, project_id, days),
        events_over_time=_fetch_events_over_time_with_passing(
            cluster_id, project_id, days
        ),
        score_trends=_fetch_score_trends(cluster, days, project_id=project_id),
        activity_heatmap=_fetch_activity_heatmap(
            cluster_id, days=max(days, 30), project_id=project_id
        ),
    )


# ---------------------------------------------------------------------------
# Sidebar endpoint
# ---------------------------------------------------------------------------


def _fetch_sidebar_ai_metadata(
    cluster: TraceErrorGroup,
    trace_ids: list[str],
    selected_trace_id: str | None = None,
    session_ids: list[str] | None = None,
    selected_session_id: str | None = None,
) -> SidebarAIMetadata:
    """Model / version / project / eval score / trace id for the sidebar.

    When ``selected_trace_id`` is provided, model/version/evalScore/traceId
    are computed from that specific trace — this keeps the sidebar in sync
    with the "Traces affected" list selection in the Overview tab. When
    absent, falls back to the cluster's latest trace and cluster-wide avg
    eval score.
    """
    project = cluster.project.name if cluster.project_id else None

    # Trace to inspect: caller's pick, or cluster's latest as fallback
    # (session-aware — resolves session members to their rep trace).
    focus_trace_id: str | None = selected_trace_id
    if focus_trace_id is None:
        focus_trace_id = _fetch_latest_trace_id_batch([str(cluster.pk)]).get(
            str(cluster.pk)
        )

    model: str | None = None
    model_version: str | None = None
    if focus_trace_id:
        with get_reader() as reader:
            llm_span = reader.first_span_by_type(
                focus_trace_id, "llm", project_id=str(cluster.project_id)
            )
        if llm_span:
            model = llm_span.model or None
            # CHSpan typed-Map string attrs live in attrs_string.
            attrs = llm_span.attrs_string or {}
            model_version = (
                attrs.get("gen_ai.request.model_version")
                or attrs.get("llm.model_version")
                or None
            )

    # When a trace is explicitly selected, report THAT trace's score.
    # Otherwise show the cluster-wide average (current no-selection default).
    # Session clusters score on session-target eval rows, not span evals.
    # Trace rows are averaged in the issue's own project: a trace id can be
    # held by other projects too. With no project no trace row counts.
    score_q = _cluster_eval_score_q(cluster)
    session_score_q = _cluster_session_score_q(cluster)
    project_id = str(cluster.project_id) if cluster.project_id else ""
    if selected_trace_id:
        eval_score = _avg_eval_score([selected_trace_id], project_id, score_q)
        if eval_score is None and selected_session_id:
            eval_score = _avg_session_eval_score([selected_session_id], session_score_q)
    else:
        eval_score = _avg_eval_score(trace_ids, project_id, score_q)
        if eval_score is None and session_ids:
            eval_score = _avg_session_eval_score(session_ids, session_score_q)
    if eval_score is not None:
        eval_score = round(eval_score, 4)

    return SidebarAIMetadata(
        model=model,
        model_version=model_version,
        project=project,
        eval_score=eval_score,
        trace_id=focus_trace_id,
    )


def _choice_label(text: str) -> str | None:
    """The ``choice`` label of a dict stored as text, else None.

    Reads JSON first, then a Python-repr dict. Plain labels, free text and
    dicts without a text ``choice`` return None.
    """
    stripped = text.strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        try:
            parsed = ast.literal_eval(stripped)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            return None
    if not isinstance(parsed, dict):
        return None
    choice = parsed.get("choice")
    return choice if isinstance(choice, str) and choice else None


def _fetch_sidebar_evaluations(
    trace_ids: list[str],
    project_id: str | None = None,
    selected_trace_id: str | None = None,
    session_ids: list[str] | None = None,
    selected_session_id: str | None = None,
) -> list[EvaluationResult]:
    """Roll up EvalLogger rows to one row per CustomEvalConfig.name.

    Type is inferred from the output shape — the spec's

    - ``output_float`` populated → ``llm_judge`` (renders as score bar)
    - ``output_bool``/``output_str`` only → ``deterministic`` (renders as
      verdict chip)

    When both are present, float wins so the score bar is always shown.

    When ``selected_trace_id`` is provided, only that trace's eval rows are
    considered — otherwise the rollup spans every trace in the cluster.
    Session-target eval rows anchor to trace_session, so ``session_ids``
    (and ``selected_session_id`` when the selected trace represents a
    session member) widen the filter for session clusters.

    A trace id can be held by projects of several organizations, so a row on a
    trace counts only when its eval config is one of ``project_id``'s own.
    Every config belongs to exactly one project, and this read keeps config
    rows only, so the config's project decides it in the same Postgres query,
    with no span read. Session rows are unchanged: a session id is one
    project's.
    """
    if selected_trace_id:
        effective_trace_ids = [selected_trace_id]
        effective_session_ids = [selected_session_id] if selected_session_id else []
    else:
        effective_trace_ids = trace_ids
        effective_session_ids = session_ids or []
    if not effective_trace_ids and not effective_session_ids:
        return []

    member_q = Q(
        trace_id__in=effective_trace_ids,
        custom_eval_config__project_id=project_id,
    )
    if effective_session_ids:
        member_q |= Q(trace_session_id__in=effective_session_ids)

    rows = list(
        EvalLogger.objects.filter(
            member_q, _SCORED_Q, custom_eval_config__isnull=False
        ).values(
            "custom_eval_config__name",
            "output_bool",
            "output_float",
            "output_str",
        )
    )
    if not rows:
        return []

    groups: dict = {}
    for r in rows:
        label = r["custom_eval_config__name"] or "Unnamed eval"
        g = groups.setdefault(
            label,
            {"bools": [], "floats": [], "strs": []},
        )
        if r["output_bool"] is not None:
            g["bools"].append(r["output_bool"])
        if r["output_float"] is not None:
            g["floats"].append(r["output_float"])
        if r["output_str"]:
            g["strs"].append(r["output_str"])

    result: list[EvaluationResult] = []
    for label, g in groups.items():
        has_floats = bool(g["floats"])
        eval_type = "llm_judge" if has_floats else "deterministic"

        # Determine result
        if has_floats:
            avg = statistics.fmean(g["floats"])
            result_str = "passed" if avg >= 0.5 else "failed"
        elif g["bools"]:
            passed = sum(1 for b in g["bools"] if b) >= (len(g["bools"]) + 1) // 2
            result_str = "passed" if passed else "failed"
        else:
            result_str = "failed"

        score: float | None = (
            round(statistics.fmean(g["floats"]), 4) if has_floats else None
        )
        value: str | None = None
        if not has_floats and g["strs"]:
            value = Counter(g["strs"]).most_common(1)[0][0]
            # A choices eval stores {"score": …, "choice": …}: show the label.
            value = _choice_label(value) or value
        elif not has_floats and g["bools"]:
            # For pure pass/fail evals, surface the verdict as the value so
            # the chip has something meaningful to render.
            value = "Passed" if result_str == "passed" else "Failed"

        result.append(
            EvaluationResult(
                label=label,
                type=eval_type,
                result=result_str,
                score=score,
                value=value,
            )
        )
    return result


def _fetch_co_occurring_issues(
    cluster_id: str, project_id: str, limit: int = 5
) -> list[CoOccurringIssue]:
    """Jaccard-rank other clusters in the same project that share traces.

    Pulls (cluster_id, trace_id) pairs for every scanner cluster in the project
    and computes Jaccard in Python. Cheap — projects have O(100) clusters max.
    """
    this_traces_set = set(_trace_ids_for_cluster(cluster_id, project_id))
    if not this_traces_set:
        return []

    ect_rows = (
        _current_memberships()
        .filter(cluster__project_id=project_id)
        .values_list("cluster__cluster_id", "trace_id")
    )

    other_traces: dict = {}
    for cid, tid in ect_rows:
        if not cid or not tid or cid == cluster_id:
            continue
        other_traces.setdefault(cid, set()).add(str(tid))

    scored: list[tuple[str, int, float]] = []
    for other_cid, traces in other_traces.items():
        shared = this_traces_set & traces
        if not shared:
            continue
        union = this_traces_set | traces
        jaccard = len(shared) / len(union) if union else 0.0
        scored.append((other_cid, len(shared), jaccard))

    scored.sort(key=lambda t: t[2], reverse=True)
    top = scored[:limit]
    if not top:
        return []

    # Hydrate with cluster metadata
    cluster_rows = TraceErrorGroup.objects.filter(
        project_id=project_id,
        cluster_id__in=[cid for cid, _, _ in top],
        deleted=False,
        target_type="error_feed",
    ).only("cluster_id", "title", "issue_category", "priority")
    cluster_map = {c.cluster_id: c for c in cluster_rows}

    result: list[CoOccurringIssue] = []
    for cid, count, jaccard in top:
        c = cluster_map.get(cid)
        if not c:
            continue
        result.append(
            CoOccurringIssue(
                id=cid,
                title=c.title or c.issue_category or cid,
                type=c.issue_category or c.issue_group or "",
                co_occurrence=round(jaccard, 3),
                count=count,
                severity=priority_to_severity(c.priority),
            )
        )
    return result


def get_sidebar(
    cluster_id: str,
    project_ids: list[str] | None = None,
    trace_id: str | None = None,
) -> FeedSidebar | None:
    """Full sidebar payload for a cluster.

    When ``trace_id`` is provided, the trace-level sections (AI Metadata +
    Evaluations) are computed for that specific trace so the sidebar stays
    in sync with the Overview tab's trace selection. Cluster-level sections
    (Timeline, Co-occurring Issues) ignore ``trace_id``.

    If ``trace_id`` is given but doesn't belong to this cluster, it's
    silently ignored and the sidebar falls back to the default "latest
    trace" view.
    """
    cluster = (
        _cluster_qs_for_access(cluster_id, project_ids)
        .select_related("project")
        .first()
    )
    if not cluster:
        return None

    project_id = str(cluster.project_id)
    member_trace_ids, member_session_ids = _cluster_member_ids(cluster_id, project_id)
    rep_map = _session_rep_trace_map(member_session_ids, project_id)
    session_by_trace = {tid: sid for sid, tid in rep_map.items()}
    trace_ids = member_trace_ids + list(rep_map.values())

    # Guardrail: only honor trace_id if it actually belongs to this cluster.
    selected_trace_id: str | None = None
    if trace_id and str(trace_id) in trace_ids:
        selected_trace_id = str(trace_id)
    # For session members, the selected trace stands in for its session —
    # eval rows anchor there.
    selected_session_id = (
        session_by_trace.get(selected_trace_id) if selected_trace_id else None
    )

    # Age since first_seen — frontend renders as integer days
    age_days: int | None = None
    if cluster.first_seen:
        delta = timezone.now() - cluster.first_seen
        age_days = max(delta.days, 0)

    timeline = SidebarTimeline(
        first_seen=cluster.first_seen,
        last_seen=cluster.last_seen,
        age_days=age_days,
    )
    ai_metadata = _fetch_sidebar_ai_metadata(
        cluster,
        trace_ids,
        selected_trace_id=selected_trace_id,
        session_ids=member_session_ids,
        selected_session_id=selected_session_id,
    )
    evaluations = _fetch_sidebar_evaluations(
        trace_ids,
        project_id,
        selected_trace_id=selected_trace_id,
        session_ids=member_session_ids,
        selected_session_id=selected_session_id,
    )
    co_occurring = _fetch_co_occurring_issues(cluster_id, project_id)

    return FeedSidebar(
        timeline=timeline,
        ai_metadata=ai_metadata,
        evaluations=evaluations,
        co_occurring_issues=co_occurring,
    )


# ---------------------------------------------------------------------------
# Deep analysis endpoints
# ---------------------------------------------------------------------------


_URGENCY_TO_PRIORITY = {
    "IMMEDIATE": "critical",
    "HIGH": "high",
    "MEDIUM": "medium",
    "LOW": "low",
}


def _urgency_to_priority(urgency: str | None) -> str:
    """Map TraceErrorDetail.urgency_to_fix (uppercase enum) to the frontend's
    lowercase priority bucket. Falls back to ``medium`` for unknown values."""
    return _URGENCY_TO_PRIORITY.get((urgency or "").upper(), "medium")


def _recommendation_title_from_category(category: str | None) -> str:
    """The error category path looks like "A > B > C"; the leaf is the most
    specific label and reads best as a card title."""
    if not category:
        return "Recommendation"
    parts = [p.strip() for p in category.split(">") if p.strip()]
    return parts[-1] if parts else category.strip()


# Cap on probable root causes surfaced per cluster — keeps the card
# readable. See the NOTE in _build_root_causes for the real upstream fix.
_MAX_ROOT_CAUSES = 4


def _build_root_causes(details: list[TraceErrorDetail]) -> list[RootCause]:
    """Flatten ``TraceErrorDetail.root_causes`` across every detail for a
    trace, dedupe, and produce a ranked ``RootCause`` list.

    Each ``TraceErrorDetail.root_causes`` is a list of free-form strings
    produced by the analysis agent; individual items are full sentences.
    Title = first clause before the first period/comma; description = the
    full string (so the card renders a natural headline + body).
    """
    # NOTE: this is a display-layer mitigation, not the real fix. Two
    # upstream problems make this list explode and both should be fixed
    # at the source, not here:
    #   1. The analysis agent over-generates root causes per trace instead
    #      of committing to the few that matter — needs a hard cap + ranking
    #      instruction in the agent prompt.
    #   2. Dedup below is exact-text only, so the same cause phrased
    #      slightly differently across traces survives as N near-duplicates
    #      — needs semantic dedup (same gap as cluster fragmentation).
    # Until those land we frequency-rank (most recurrent cause first) and
    # cap the list so the card stays readable.
    counts: dict = {}
    for d in details:
        for raw in d.root_causes or []:
            if not raw:
                continue
            text = str(raw).strip()
            if not text:
                continue
            key = text.lower()
            entry = counts.get(key)
            if entry is None:
                counts[key] = {"text": text, "count": 1}
            else:
                entry["count"] += 1

    # Most-recurrent first; stable on first-seen order for ties.
    ranked = sorted(counts.values(), key=lambda e: -e["count"])

    result: list[RootCause] = []
    for rank, entry in enumerate(ranked[:_MAX_ROOT_CAUSES], start=1):
        text = entry["text"]
        # Headline: first clause before . or ,
        split_idx = min(
            (i for i in (text.find("."), text.find(",")) if i > 0),
            default=-1,
        )
        title = text[:split_idx].strip() if split_idx > 0 else text
        if len(title) > 120:
            title = title[:117].rstrip() + "..."
        result.append(RootCause(rank=rank, title=title, description=text))
    return result


def _build_recommendations(
    details: list[TraceErrorDetail], root_causes: list[RootCause]
) -> list[Recommendation]:
    """Produce one ``Recommendation`` card per ``TraceErrorDetail`` row.

    ``root_cause_link`` points into ``root_causes`` by rank — we match
    each detail's primary root cause against the deduped global list so
    the frontend can highlight the linkage.
    """
    # Index for quick lookup: normalized text → rank
    by_text: dict = {rc.description.lower(): rc.rank for rc in root_causes}

    result: list[Recommendation] = []
    for d in details:
        linked_rank: int | None = None
        for raw in d.root_causes or []:
            if not raw:
                continue
            linked_rank = by_text.get(str(raw).strip().lower())
            if linked_rank:
                break

        result.append(
            Recommendation(
                id=d.error_id,
                title=_recommendation_title_from_category(d.category),
                description=(d.recommendation or "").strip() or (d.description or ""),
                priority=_urgency_to_priority(d.urgency_to_fix),
                root_cause_link=linked_rank,
                immediate_fix=(d.immediate_fix or "").strip() or None,
                # ``llm_analysis`` is the agent's reasoning blob — useful as
                # "insights" context under the expandable card.
                insights=(d.llm_analysis or "").strip() or None,
                evidence=[str(s) for s in (d.evidence_snippets or []) if s],
            )
        )
    return result


def _cluster_has_trace(
    cluster_id: str, trace_id: str, project_ids: list[str] | None = None
) -> bool:
    """Guardrail: the POST / GET endpoints only act on traces that are
    actually linked to the given cluster. Prevents a user from analyzing
    an arbitrary trace by hitting the wrong URL."""
    qs = _current_memberships().filter(
        cluster__cluster_id=cluster_id, trace_id=trace_id
    )
    if project_ids is not None:
        qs = qs.filter(cluster__project_id__in=project_ids)
    return qs.exists()


def _cluster_trace_project_id(
    cluster_id: str, trace_id: str, project_ids: list[str] | None = None
) -> str | None:
    """The project of the accessible cluster that links ``trace_id``, or None.

    One query, so the access check and the trace link are the same cluster
    row. Deep analysis reads, bills and stores in this project: a trace id is
    not unique across projects and organizations."""
    project_id = (
        _current_memberships()
        .filter(
            cluster__in=_cluster_qs_for_access(cluster_id, project_ids),
            trace_id=trace_id,
        )
        .order_by("cluster__project_id")
        .values_list("cluster__project_id", flat=True)
        .first()
    )
    return str(project_id) if project_id else None


def get_deep_analysis(
    cluster_id: str, trace_id: str, project_ids: list[str] | None = None
) -> DeepAnalysisResponse | None:
    """Read the cached deep analysis for ``trace_id`` within ``cluster_id``.

    Returns ``None`` when the cluster doesn't exist or the trace isn't
    part of it. Otherwise always returns a response — the ``status``
    field tells the frontend whether data is available.
    """
    project_id = _cluster_trace_project_id(cluster_id, trace_id, project_ids)
    if project_id is None:
        return None

    from tracer.services.analysis_result_snapshot import trace_snapshot

    lifecycle, analysis = trace_snapshot(trace_id, project_ids=project_ids)
    if lifecycle is not None and lifecycle.status != "completed":
        return DeepAnalysisResponse(
            status=deep_analysis_state.background_status(lifecycle),
            trace_id=str(trace_id),
            code=lifecycle.reason_code or None
            if lifecycle.status == "aborted"
            else None,
        )

    # Completed background status and children belong to the same pinned UUID.
    # Only legacy traces retain the cache-based status contract.
    status = (
        ("done" if analysis else "failed")
        if lifecycle is not None
        else deep_analysis_state.status(
            str(trace_id), has_analysis=bool(analysis), project_ids=project_ids
        )
    )

    if not analysis or status != "done":
        return DeepAnalysisResponse(
            status=status,
            trace_id=str(trace_id),
            code=deep_analysis_state.failure_code(
                str(trace_id), project_ids=project_ids
            )
            if status == "failed"
            else None,
        )

    details = analysis._analysis_snapshot_details
    root_causes = _build_root_causes(details)
    recommendations = _build_recommendations(details, root_causes)

    # Show the first IMMEDIATE-urgency immediate_fix as the headline fix —
    # if none, fall back to the first non-empty immediate_fix we find.
    immediate_fix: str | None = None
    for d in details:
        if (d.urgency_to_fix or "").upper() == "IMMEDIATE" and d.immediate_fix:
            immediate_fix = d.immediate_fix.strip()
            break
    if immediate_fix is None:
        for d in details:
            if d.immediate_fix:
                immediate_fix = d.immediate_fix.strip()
                break

    return DeepAnalysisResponse(
        status="done",
        trace_id=str(trace_id),
        root_causes=root_causes,
        recommendations=recommendations,
        immediate_fix=immediate_fix,
    )


def dispatch_deep_analysis(
    cluster_id: str,
    trace_id: str,
    project_ids: list[str] | None = None,
    force: bool = False,
) -> DeepAnalysisDispatchResponse | None:
    """POST handler for running deep analysis on a single trace.

    Semantics:

    - If the cluster or trace doesn't exist (or isn't linked), return
      ``None`` so the view returns 404.
    - If cached results already exist and ``force=False``, return a
      ``done`` response without dispatching — the frontend will just
      scroll to the existing panel.
    - If background analysis is disabled, return ``temporarily_unavailable``
      without claiming a running marker or dispatching (including forced runs).
      The view maps this to its existing HTTP 400 error envelope.
    - If the trace is already running, return ``running`` without
      re-dispatching (idempotent double-click protection).
    - Otherwise: claim the running marker and dispatch the Temporal
      activity. The view returns HTTP 200 with status ``running``.
    """
    from tfc.capabilities.background_analysis import background_analysis_enabled

    project_id = _cluster_trace_project_id(cluster_id, trace_id, project_ids)
    if project_id is None:
        return None

    if not _cluster_has_trace(cluster_id, trace_id, project_ids):
        return None

    lifecycle = background_analysis_state.get_state(trace_id, project_ids=project_ids)
    replace_partial = False
    if lifecycle is not None:
        if lifecycle.status == "completed" and not force:
            return DeepAnalysisDispatchResponse(status="done", trace_id=str(trace_id))
    else:
        has_analysis = TraceErrorAnalysis.objects.filter(trace_id=trace_id).exists()

        # Idempotent click: cached result exists and user didn't ask for a
        # re-run → no-op, frontend reads existing results from GET.
        state = deep_analysis_state.status(
            str(trace_id), has_analysis=has_analysis, project_ids=project_ids
        )
        if state == "done" and not force:
            return DeepAnalysisDispatchResponse(status="done", trace_id=str(trace_id))
        # Retry must replace partial findings, not have the legacy worker skip
        # the run merely because a pre-abort analysis row exists.
        replace_partial = state == "failed" and has_analysis

    # One switch dominates both dispatch paths below, including forced runs.
    if not background_analysis_enabled():
        return DeepAnalysisDispatchResponse(
            status="temporarily_unavailable", trace_id=str(trace_id)
        )

    if lifecycle is not None:
        generation = background_analysis_state.begin(lifecycle.project_id, trace_id)
        if generation is not None:
            try:
                # Keep the existing legacy retry worker; only its lifecycle is
                # generation-fenced. Always replace aborted/previous findings.
                from tracer.tasks import run_deep_analysis_on_demand

                run_deep_analysis_on_demand.delay(
                    str(trace_id),
                    True,
                    project_id=str(lifecycle.project_id),
                    generation=generation,
                )
            except Exception:
                background_analysis_state.abort(
                    lifecycle.project_id,
                    trace_id,
                    generation,
                    "analysis_dispatch_failed",
                    expected_status="retry_pending",
                )
                raise
        return DeepAnalysisDispatchResponse(status="running", trace_id=str(trace_id))

    # Keep the Temporal runtime out of disabled/cached requests.
    from tracer.tasks import run_deep_analysis_on_demand

    # Atomic claim (cache.add): a second click while a run is in flight gets
    # False and returns ``running`` without re-dispatching. ``force`` re-runs
    # even mid-flight (the marker is already set, so the guard is skipped).
    claimed = deep_analysis_state.set_running(str(trace_id))
    if not claimed and not force:
        return DeepAnalysisDispatchResponse(status="running", trace_id=str(trace_id))

    run_deep_analysis_on_demand.delay(str(trace_id), bool(force or replace_partial))

    return DeepAnalysisDispatchResponse(status="running", trace_id=str(trace_id))

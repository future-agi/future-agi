"""
DB helpers for the Error Feed API.

Returns typed dataclasses from tracer.types.feed_types — no raw dicts.
Pure data-access layer: no HTTP, no business logic. Service layer composes.
"""

import json
import random
import re
import statistics
import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

import numpy as np
import structlog
from django.conf import settings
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
    IntegerField,
    Max,
    Q,
    QuerySet,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Left, TruncDate
from django.utils import timezone

from tracer.models.observation_span import EvalLogger, EvalTargetType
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
from tracer.queries import deep_analysis_state
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.clickhouse.v2.span_reader import CHSpan, merge_span_attributes
from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_UNAVAILABLE_KEY,
    CSV_UNAVAILABLE_PREFIX,
    unavailable_sides,
)
from tracer.services.feed_recording_gate import (
    TraceEvidenceUnavailable,
    strict_text,
    traces_require_strict,
    withheld_trace_keys,
)
from tracer.services.grouping.human_edits import (
    GroupingHumanEditUnavailable,
    edit_grouping_issue,
    is_grouping_issue,
)
from tracer.services.simulation_recordings import trace_evidence_key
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
    from tracer.services.simulation_recordings import TracePageRecordingGate

logger = structlog.get_logger(__name__)
User = get_user_model()


# Coerce EvalLogger rows to a 0..1 score in SQL: prefer output_float when set,
# otherwise treat output_bool as 1.0/0.0. Mirrors the pattern in
# tracer/views/trace.py so eval aggregation has one canonical shape.
EVAL_SCORE_EXPR = Case(
    When(output_float__isnull=False, then=F("output_float")),
    When(output_bool=True, then=Value(1.0)),
    When(output_bool=False, then=Value(0.0)),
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


def voice_project_providers(project_ids: list[str]) -> dict[str, str]:
    """Map voice project_id -> configured ObservabilityProvider.provider.

    Returns the raw provider slug (e.g. ``vapi``, ``retell``, ``livekit``,
    ``others``) from the voice ``AgentDefinition``'s observability provider so
    callers can distinguish hosted voice providers from code-based agents.
    """
    return _voice_projects(project_ids)[1]


def _voice_projects(project_ids: list[str]) -> tuple[set[str], dict[str, str]]:
    """Keep voice modality even when every provider slug for a project is blank."""
    from simulate.models.agent_definition import AgentDefinition, AgentTypeChoices

    if not project_ids:
        return set(), {}
    rows = (
        AgentDefinition.objects.filter(
            observability_provider__project_id__in=project_ids,
            agent_type=AgentTypeChoices.VOICE,
        )
        .order_by("id")
        .values_list(
            "observability_provider__project_id",
            "observability_provider__provider",
        )
    )
    voice_ids: set[str] = set()
    providers: dict[str, str] = {}
    for pid, provider in rows:
        key = str(pid)
        voice_ids.add(key)
        if key not in providers and provider:
            providers[key] = str(provider)
    return voice_ids, providers


def voice_provider_for_project(project_id) -> str | None:
    """Single-project convenience over voice_project_providers."""
    return voice_project_providers([str(project_id)]).get(str(project_id))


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


def _member_units(qs: QuerySet) -> QuerySet:
    """One row per legacy/eval member (a trace, or a session), newest first.

    A trace member groups as (trace_id, trace_id); a session member as
    (session_id, None). Provenance-only rows (no target) are dropped.
    """
    return cast(
        "QuerySet[Any, Any]",
        qs.annotate(unit=Coalesce("trace_id", "trace_session_id"))
        .filter(unit__isnull=False)
        .order_by()
        .values("unit", "trace_id")
        .annotate(latest=Max("occurrence_at"))
        .order_by("-latest", "unit"),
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


_TREND_DAYS = 14
_LIST_TREND_DAYS = 7


def _fetch_trends_batch(cluster_pks: list[str], days: int = _TREND_DAYS) -> dict:
    """
    Return {cluster_pk: [TrendPoint, ...]} with sparse daily UTC buckets over a
    rolling `days` window.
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
        .annotate(bucket=TruncDate("occurrence_at", tzinfo=UTC))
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


def _page_members(
    cluster_pks: list[str],
) -> tuple[dict[_MemberKey, datetime], dict[str, list[TrendPoint]]]:
    """Keep the newest occurrence per member and count every finding per UTC day.

    Trends are exactly `_LIST_TREND_DAYS` zero-filled points per cluster, one
    per UTC date, oldest first, ending today; future-dated rows are not counted.
    """
    today = datetime.combine(
        timezone.now().astimezone(UTC).date(), datetime.min.time(), UTC
    )
    day_starts = [
        today - timedelta(days=_LIST_TREND_DAYS - 1 - n)
        for n in range(_LIST_TREND_DAYS)
    ]
    # Occurrences outside the window still contribute to counts and latest
    # trace selection. Collapse them into one null bucket per member.
    rows = (
        _members_with_occurrence_time()
        .filter(cluster_id__in=cluster_pks)
        .order_by()
        .annotate(
            bucket=Case(
                When(
                    occurrence_at__gte=day_starts[0],
                    occurrence_at__lt=today + timedelta(days=1),
                    then=TruncDate("occurrence_at", tzinfo=UTC),
                ),
            )
        )
        .values_list(
            "trace_id",
            "trace_session_id",
            "cluster_id",
            "cluster__project_id",
            "bucket",
        )
        .annotate(latest=Max("occurrence_at"), occurrences=Count("id"))
    )
    members: dict[_MemberKey, datetime] = {}
    daily: dict[str, Counter[date]] = defaultdict(Counter)
    for tid, sid, cid, pid, bucket, latest, occurrences in rows.iterator():
        key = (tid, sid, cid, pid)
        if key not in members or latest > members[key]:
            members[key] = latest
        if bucket is not None:
            daily[str(cid)][bucket] += occurrences

    trends = {
        pk: [
            TrendPoint(
                timestamp=day,
                value=daily[pk][day.date()],
                users=0,
            )
            for day in day_starts
        ]
        for pk in cluster_pks
    }
    return members, trends


_SessionTraces = dict[str, dict[str, list[str]]]


def _member_session_traces(members: Collection[_MemberKey]) -> _SessionTraces:
    """Resolve all turns of session members once per project."""
    sessions: dict[str, set[str]] = defaultdict(set)
    for tid, sid, _cid, pid in members:
        if sid and not tid:
            sessions[str(pid)].add(str(sid))
    if not sessions:
        return {}
    with get_reader() as reader:
        return {
            pid: reader.session_trace_ids_map(pid, list(sids))
            for pid, sids in sessions.items()
        }


def _fetch_users_affected_batch(
    members: Collection[_MemberKey], *, session_traces: _SessionTraces | None = None
) -> dict:
    """
    Return {cluster_pk: distinct_end_user_count}.

    A trace can belong to multiple clusters. Count its users once in each
    cluster, including users of every turn of a session member.
    """
    if session_traces is None:
        session_traces = _member_session_traces(members)
    trace_to_clusters: dict[str, set[str]] = defaultdict(set)
    project_ids: set[str] = set()
    for trace_pk, session_pk, cluster_pk, project_pk in members:
        cid = str(cluster_pk)
        pid = str(project_pk)
        project_ids.add(pid)
        if trace_pk:
            trace_to_clusters[str(trace_pk)].add(cid)
        elif session_pk:
            for tid in session_traces[pid].get(str(session_pk), []):
                trace_to_clusters[tid].add(cid)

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


def _fetch_sessions_batch(members: Collection[_MemberKey]) -> dict:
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


def _user_and_session_counts(cluster_pks: list[str]) -> tuple[dict, dict]:
    members = _cluster_member_keys(cluster_pks)
    return _fetch_users_affected_batch(members), _fetch_sessions_batch(members)


def _latest_page_traces(
    members: dict[_MemberKey, datetime], session_traces: _SessionTraces
) -> dict[str, str]:
    """Prefer a direct trace, falling back to the newest session's latest turn."""
    latest: dict[uuid.UUID, _MemberKey] = {}
    for key, occurred_at in members.items():
        tid, sid, cid, _pid = key
        if tid is None and sid is None:
            continue
        previous = latest.get(cid)
        if previous is None or (tid is not None, occurred_at) > (
            previous[0] is not None,
            members[previous],
        ):
            latest[cid] = key

    out: dict[str, str] = {}
    fallback: dict[str, dict[str, str]] = defaultdict(dict)
    for tid, sid, cid, pid in latest.values():
        if tid:
            out[str(cid)] = str(tid)
        elif sid:
            turns = session_traces[str(pid)].get(str(sid))
            if not turns:
                continue
            if len(turns) == 1:
                out[str(cid)] = turns[0]
            else:
                fallback[str(pid)][str(cid)] = str(sid)

    for project, sessions in fallback.items():
        ordered = _session_traces_map(
            list(set(sessions.values())), project, resolved=session_traces[project]
        )
        for cluster, session in sessions.items():
            if session in ordered:
                out[cluster] = ordered[session][0]
    return out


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
    voice_provider: str | None = None,
    root_cause_preview: str | None = None,
    events_7d: int | None = None,
) -> FeedListRow:
    """Build a FeedListRow from a TraceErrorGroup + pre-fetched batch data."""
    assignees: list[str] = []
    if cluster.assignee:
        assignees.append(cluster.assignee.email or str(cluster.assignee.id))

    return FeedListRow(
        cluster_id=cluster.cluster_id,
        source=cluster.source or "scanner",
        modality=modality,
        voice_provider=voice_provider,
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
        root_cause_preview=root_cause_preview,
        events_7d=events_7d,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


_ROOT_CAUSE_PREVIEW_CHARS = 300


def _root_cause_preview(head: str | None) -> str | None:
    """List-row cause line: the start of the cached RCA synthesis, served
    without URLs like ``rca.synthesis`` on the detail."""
    text = " ".join((strict_text(head) or "").split())
    return text or None


_LIST_CLUSTER_FIELDS = (
    "id",
    "cluster_id",
    "source",
    "title",
    "issue_category",
    "issue_group",
    "status",
    "status_origin",
    "status_revision",
    "status_changed_at",
    "escalation_state",
    "priority",
    "severity_assessment_status",
    "severity_source",
    "severity_reason",
    "error_count",
    "unique_traces",
    "fix_layer",
    "first_seen",
    "last_seen",
    "project_id",
    "project__name",
    "assignee_id",
    "assignee__email",
    "external_issue_url",
    "external_issue_id",
)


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
        qs = qs.order_by(order, "-last_seen", "id")
    else:
        order = f"-{sort_by}" if sort_dir == "desc" else sort_by
        qs = qs.order_by(order, "id")

    total = qs.count()
    clusters = []
    if offset < total:
        clusters = list(
            qs.only(*_LIST_CLUSTER_FIELDS).annotate(
                rca_preview_head=Left("rca_synthesis", _ROOT_CAUSE_PREVIEW_CHARS)
            )[offset : offset + limit]
        )
    if stages is not None:
        stages.page_selected(len(clusters))
        if clusters:
            stages.outcome = "ok"
        else:
            stages.outcome = "empty_page" if project_ids else "empty_scope"

    if not clusters:
        return FeedListResponse(data=[], total=total, limit=limit, offset=offset)

    cluster_pks = [str(c.pk) for c in clusters]
    members, trends_map = _page_members(cluster_pks)
    if stages is not None:
        stages.move("member_enrich")
        stages.members_selected(len(members))
    session_traces = _member_session_traces(members)
    users_map = _fetch_users_affected_batch(members, session_traces=session_traces)
    sessions_map = _fetch_sessions_batch(members)
    if stages is not None:
        stages.move("latest")
    latest_trace_map = _latest_page_traces(members, session_traces)
    if stages is not None:
        stages.move("build_rows")
    voice_pids, voice_providers = _voice_projects(
        list(dict.fromkeys(str(c.project_id) for c in clusters))
    )

    rows = [
        _row_from_cluster(
            c,
            trends=trends_map.get(str(c.pk), []),
            users_affected=users_map.get(str(c.pk), 0),
            sessions=sessions_map.get(str(c.pk), 0),
            latest_trace_id=latest_trace_map.get(str(c.pk)),
            modality="voice" if str(c.project_id) in voice_pids else "text",
            voice_provider=voice_providers.get(str(c.project_id)),
            root_cause_preview=_root_cause_preview(
                getattr(c, "rca_preview_head", None)
            ),
            # The 7-day total is the sum of the same 7 points, never a 2nd count.
            events_7d=sum(p.value for p in trends_map.get(str(c.pk), [])),
        )
        for c in clusters
    ]

    return FeedListResponse(data=rows, total=total, limit=limit, offset=offset)


def get_stats(
    project_ids: list[str], *, time_range_days: int | None = None
) -> FeedStats:
    """Top stats bar: counts by status."""
    qs = _base_qs(project_ids)
    if time_range_days:
        since = timezone.now() - timedelta(days=time_range_days)
        qs = qs.filter(last_seen__gte=since)

    counts = qs.values("status").annotate(n=Count("id"))
    status_counts = {row["status"]: row["n"] for row in counts}

    return FeedStats(
        total_errors=sum(status_counts.values()),
        escalating=status_counts.get(FeedIssueStatus.ESCALATING, 0),
        for_review=status_counts.get(FeedIssueStatus.FOR_REVIEW, 0),
        reopened=status_counts.get(FeedIssueStatus.REOPENED, 0),
        acknowledged=status_counts.get(FeedIssueStatus.ACKNOWLEDGED, 0),
        resolved=status_counts.get(FeedIssueStatus.RESOLVED, 0),
    )


def get_cluster_detail(
    cluster_id: str, project_ids: list[str] | None = None, organization: Any = None
) -> FeedDetailCore | None:
    """
    Full detail core for a single cluster.

    If project_ids is None, finds by cluster_id alone (unique in practice since
    cluster_id is hashed from project+content).

    The success and representative previews are served under the recording
    gate of their traces in ``organization`` (``_feed_recording_gate``): a
    withheld trace's preview, and every preview where ``organization`` is
    ``None``, is served in strict mode, with no URL at all. The RCA's
    synthesis, fix and trail are always served in strict mode, with no URL
    at all, whatever traces it cites and whatever the organization: nothing
    is read for them, so they never make the detail unavailable.
    """
    qs = (
        TraceErrorGroup.objects.filter(deleted=False, target_type="error_feed")
        .select_related("project", "assignee", "issue_state")
        .defer("rca_trace")
        .exclude(issue_state__dirty=True)
        .exclude(issue_state__retired=True)
    )
    if project_ids is not None:
        qs = qs.filter(project_id__in=project_ids)
    cluster = qs.filter(cluster_id=cluster_id).order_by("id").first()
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

    is_voice = is_voice_project(cluster.project_id)
    voice_provider = (
        voice_provider_for_project(cluster.project_id) if is_voice else None
    )
    row = _row_from_cluster(
        cluster,
        trends=trends_map.get(cluster_pk, []),
        users_affected=users_map.get(cluster_pk, 0),
        sessions=sessions_map.get(cluster_pk, 0),
        latest_trace_id=latest_trace_map.get(cluster_pk),
        modality="voice" if is_voice else "text",
        voice_provider=voice_provider,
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
                    deleted=False,
                )
                .filter(Q(output_bool=True) | Q(output_float__gte=1.0))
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
            passing_trace_id = (
                EvalLogger.objects.filter(
                    custom_eval_config__project_id=cluster.project_id,
                    custom_eval_config_id=cluster.eval_config_id,
                    deleted=False,
                )
                .filter(Q(output_bool=True) | Q(output_float__gte=1.0))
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

    previews = [p for p in (success_trace, representative_trace) if p is not None]
    gate = _feed_recording_gate(
        organization, str(cluster.project_id), [p.trace_id for p in previews]
    )
    for preview in previews:
        gate.preview(preview)

    from tracer.services.simulation_recordings import strict_mode_value

    # The RCA's synthesis, fix and trail (its frames' open tool args and
    # results included) are always served in strict mode, with no URL at all,
    # whatever traces it cites: nothing is read for them.
    rca = RcaSummary(
        synthesis=strict_mode_value(cluster.rca_synthesis),
        fix=strict_mode_value(cluster.rca_fix),
        confidence=cluster.rca_confidence,
        evidence_trace_ids=cluster.rca_evidence_trace_ids or [],
        analyzed_at=cluster.rca_at,
        failures_at_run=cluster.rca_failures_at_run,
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


def get_cluster_rca_trace(
    cluster_id: str,
    project_ids: list[str] | None = None,
) -> list[dict] | None:
    """Lazy read of a cluster's persisted RCA investigation trail.

    Returns ``None`` when the cluster is missing, retired, dirty, or outside
    ``project_ids``. Trail frames are always served in strict mode (no URLs).
    """
    qs = (
        TraceErrorGroup.objects.filter(deleted=False, target_type="error_feed")
        .exclude(issue_state__dirty=True)
        .exclude(issue_state__retired=True)
        .only("id", "rca_trace")
    )
    if project_ids is not None:
        qs = qs.filter(project_id__in=project_ids)
    cluster = qs.filter(cluster_id=cluster_id).order_by("id").first()
    if not cluster:
        return None
    from tracer.services.simulation_recordings import strict_mode_value

    sanitized = strict_mode_value(cluster.rca_trace or [])
    return sanitized if isinstance(sanitized, list) else []


class InvalidFeedAssignee(ValueError):
    """The requested assignee is not eligible for this issue."""


class InvalidFeedStatusTransition(ValueError):
    """The requested status transition is not permitted from the current status."""


def _validate_status_transition(current_status: str, target_status: str) -> None:
    """Validate manual status transitions matching the Error Feed UI."""
    if target_status == current_status:
        return
    if (
        target_status == FeedIssueStatus.REOPENED
        and current_status != FeedIssueStatus.RESOLVED
    ):
        raise InvalidFeedStatusTransition(
            f"Cannot transition issue status from {current_status!r} to {target_status!r}"
        )


def update_cluster(
    cluster_id: str,
    project_ids: list[str] | None,
    payload: FeedUpdatePayload,
    organization: Any = None,
) -> FeedDetailCore | None:
    """Update status/severity/assignee on a cluster, return fresh detail.

    The detail is read as ``get_cluster_detail`` reads it in ``organization``.
    The update is saved before the detail is read, so where the recording
    gate of its traces reaches no verdict (``TraceEvidenceUnavailable``,
    ``RecordingLookupUnavailable``), the detail is read again as where the
    organization is unknown: every preview in strict mode, with no URL at
    all, as the RCA always is, and nothing read for the gate.
    """
    qs = TraceErrorGroup.objects.filter(
        cluster_id=cluster_id, deleted=False, target_type="error_feed"
    )
    if project_ids is not None:
        qs = qs.filter(project_id__in=project_ids)
    cluster = qs.first()
    if not cluster:
        return None

    from tracer.services.feed_alerts.events import issue_snapshot, record_issue_event
    from tracer.services.simulation_recordings import (
        RecordingLookupUnavailable,
        TraceEvidenceUnavailable,
    )

    with transaction.atomic():
        alert_before = issue_snapshot(cluster)
        changed = False
        if is_grouping_issue(cluster.pk):

            def _mutate_grouping(current: TraceErrorGroup) -> list[str]:
                nonlocal changed
                fields = _set_cluster_update_fields(current, payload, changed_only=True)
                changed = bool(fields)
                return fields

            try:
                edit_grouping_issue(
                    cluster.pk,
                    _mutate_grouping,
                    protect_on_intent=False,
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
                changed = True
                cluster.save(update_fields=[*update_fields, "updated_at"])
        if changed:
            record_issue_event(
                cluster=cluster,
                before=alert_before,
                source_key=f"feed-patch:{uuid.uuid4()}",
            )

    try:
        return get_cluster_detail(cluster_id, project_ids, organization)
    except (TraceEvidenceUnavailable, RecordingLookupUnavailable) as exc:
        # A retry would save the update again, so the saved update is
        # answered, its previews and RCA with no URL at all.
        logger.warning(
            "feed_update_detail_recordings_unavailable",
            cluster_id=cluster_id,
            error_type=type(exc.__cause__ or exc).__name__,
        )
        return get_cluster_detail(cluster_id, project_ids, None)


def _set_cluster_update_fields(
    cluster: TraceErrorGroup,
    payload: FeedUpdatePayload,
    *,
    changed_only: bool = False,
) -> list[str]:
    """Apply the existing PATCH fields; F6 versions only actual changes."""

    update_fields: list[str] = []

    if payload.status is not None:
        _validate_status_transition(cluster.status, payload.status)
        if cluster.status != payload.status or cluster.status_origin != "manual":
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
            # An active OrganizationMembership is the source of truth, as in
            # User.can_access_organization. Removing a member only deactivates
            # the membership and keeps the legacy User.organization FK, so the
            # FK alone must not make a user eligible.
            org_id = cluster.project.organization_id
            user = (
                User.objects.filter(
                    email__iexact=payload.assignee,
                    is_active=True,
                    organization_memberships__organization_id=org_id,
                    organization_memberships__is_active=True,
                    organization_memberships__deleted=False,
                )
                .distinct()
                .first()
            )
            if user is None:
                raise InvalidFeedAssignee(
                    "Assignee is not an active member of this organization"
                )
        if not changed_only or cluster.assignee_id != (user.id if user else None):
            cluster.assignee = user
            update_fields.append("assignee")

    return update_fields


# ---------------------------------------------------------------------------
# Recording gate
# ---------------------------------------------------------------------------

# The wall of the probe and the evidence read of the traces one feed read
# serves, the one the trace list's row gate runs under.
FEED_RECORDING_GATE_WALL_MS: int = int(
    cast(Any, settings).INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
)


class _CardSources:
    """What the Overview cards serve that is read from more than a card's own
    root span (``_fetch_representative_traces``), kept for the recording gate.

    ``spans`` holds the attributed span of each Omega step, by ``(trace_id,
    span_id)``, as the reel reads it (``_finding_span_context``).
    ``session_traces`` holds, for a card whose judge reason is its session's
    evaluation, every trace of that session, by the card's trace id.
    """

    def __init__(self) -> None:
        self.spans: dict[tuple[str, str], dict] = {}
        self.session_traces: dict[str, list[str]] = {}


def _joined_step(step: Any) -> Any:
    """A reel step with its text joined back into one string where
    highlighting split it into segments (``_highlight_text``), so a URL split
    across segments is read whole. A copy where it changes; ``step`` itself
    is not changed."""
    text = step.get("text") if isinstance(step, dict) else None
    if not isinstance(text, list):
        return step
    joined = "".join(
        str(segment.get("t") or "") if isinstance(segment, dict) else str(segment)
        for segment in text
    )
    return {**step, "text": joined}


class _FeedRecordingGate:
    """The recording gate of the traces one feed read serves, each by its
    ``(project_id, trace_id)`` (``_feed_recording_gate``).

    Everything served of a trace whose recordings are withheld
    (``TracePageRecordingGate``) is served in strict mode, with no URL at all
    (``strict_mode_value``). So is everything served of any trace where there
    is no gate (the organization is unknown), and of a trace the gate was not
    built for, as it has no verdict.
    """

    def __init__(
        self,
        gate: "TracePageRecordingGate | None",
        project_id: str,
        trace_ids: Iterable[str],
    ) -> None:
        self._gate = gate
        self._project_id = project_id
        self._trace_ids = frozenset(trace_ids)

    def withholds_trace(self, trace_id: Any) -> bool:
        """Whether what is served of this trace is served in strict mode."""
        if self._gate is None or not trace_id or str(trace_id) not in self._trace_ids:
            return True
        return self._gate.withholds_trace((self._project_id, str(trace_id)))

    @property
    def withholds_any(self) -> bool:
        """Whether anything served is served in strict mode: where there is
        no gate, or it withholds any trace it was built for."""
        return self._gate is None or any(
            self.withholds_trace(trace_id) for trace_id in self._trace_ids
        )

    def value(self, value: Any, trace_id: Any) -> Any:
        """``value``, served of ``trace_id``: in strict mode where the trace
        is withheld, otherwise as it is."""
        from tracer.services.simulation_recordings import strict_mode_value

        if not self.withholds_trace(trace_id):
            return value
        return strict_mode_value(value)

    def preview(self, preview: TracePreview) -> None:
        """Serve a trace preview's input and output as its trace's gate
        decides. Changes it in place."""
        preview.input = self.value(preview.input, preview.trace_id)
        preview.output = self.value(preview.output, preview.trace_id)

    def reel(self, steps: list[dict], trace_id: Any) -> Any:
        """A reel served of ``trace_id``: in strict mode where the trace is
        withheld, each step's text joined back into one string first where
        highlighting split it (``_joined_step``), so a URL split across its
        segments is left out whole; otherwise as it is."""
        if not self.withholds_trace(trace_id):
            return steps
        return self.value([_joined_step(step) for step in steps], trace_id)

    def card(
        self,
        card: RepresentativeTrace,
        pass_trace_id: str | None,
        session_trace_ids: Iterable[str] = (),
    ) -> None:
        """Serve an Overview card as the gate decides: its input, output and
        fail reel (every step's text, raw excerpt and span previews) by its
        own trace. Its judge reason is read from its own trace and, where it
        is its session's evaluation, from every trace of the session
        (``session_trace_ids``): in strict mode where any of them is withheld.
        Its pass reel is read from the passing trace: in strict mode where
        that trace is withheld, and with the rest of the card where the card's
        own trace is. Changes it in place."""
        from tracer.services.simulation_recordings import strict_mode_value

        evidence = card.evidence
        evidence.input = self.value(evidence.input, card.id)
        evidence.output = self.value(evidence.output, card.id)
        evidence.fail_reel = self.reel(evidence.fail_reel, card.id)
        if self.withholds_trace(card.id) or any(
            self.withholds_trace(trace_id) for trace_id in session_trace_ids
        ):
            evidence.judge_reason = strict_mode_value(evidence.judge_reason)
        pass_trace = card.id if self.withholds_trace(card.id) else pass_trace_id
        evidence.pass_reel = self.reel(evidence.pass_reel, pass_trace)

    def key_moments(self, moments: Iterable[KeyMoment]) -> None:
        """Serve key moments read across several traces: each by the trace it
        is read from, and one whose trace is not known in strict mode wherever
        any trace served is withheld. Changes them in place."""
        from tracer.services.simulation_recordings import strict_mode_value

        unknown_withheld = self.withholds_any
        for moment in moments:
            if moment.trace_id is None:
                withheld = unknown_withheld
            else:
                withheld = self.withholds_trace(moment.trace_id)
            if withheld:
                moment.kevinified = strict_mode_value(moment.kevinified)
                moment.verbatim = strict_mode_value(moment.verbatim)


def _span_field(span: Any, name: str) -> Any:
    """A field of a span (``CHSpan``) or of a span row read by column."""
    if isinstance(span, Mapping):
        return span.get(name)
    return getattr(span, name, None)


def _gate_row_attributes(span: Any) -> dict[str, Any]:
    """A span's attributes as the trace list reads a row's: its typed maps
    with ``attributes_extra`` merged over them. A new ``{}`` where there is
    no span (a trace with no root span)."""
    if span is None:
        return {}
    return merge_span_attributes(
        _span_field(span, "attrs_string"),
        _span_field(span, "attrs_number"),
        _span_field(span, "attrs_bool"),
        _span_field(span, "attributes_extra"),
    )


def _feed_recording_gate(
    organization: Any,
    project_id: str,
    trace_ids: Iterable[Any],
    *,
    spans: Iterable[Mapping[str, Any]] = (),
    also: Iterable[Any] = (),
) -> _FeedRecordingGate:
    """The recording gate of the traces one feed read serves, built as the
    trace list builds the gate of its rows (``_trace_row_gate``).

    Each trace of ``trace_ids`` is keyed by ``(project_id, trace_id)`` and
    read as a row by its root span, read here with its heavy columns: its
    attributes with ``attributes_extra`` merged over them, its metadata and
    the marks of its resource attributes. Each of ``spans``, the other spans
    the read serves of a trace (span rows holding ``trace_id``), is one row
    more of its trace, read by its own attributes and metadata. Each trace
    of ``also`` is one the read serves something of in aggregate only (the
    other traces of a session whose evaluation a card serves): it is read as
    a row by its root span too, its heavy columns included, as the session
    list reads every root of a session's traces, so a link an earlier trace
    of the session holds starts the read. A trace whose root span is not
    read (none is stored, or the trace is one of ``spans`` only) adds a row
    that names nothing.

    Where a row names a call or a simulation mark, or the organization has
    any simulation run (``spans_may_link_a_call``), or else a span of any of
    the traces has a resource mark path (``read_resource_marked_traces``, one
    bounded probe asked only where nothing else starts the read), every
    trace is decided by every physical row of it with the evidence read
    (``read_trace_evidence``), and a trace with no row in the trace store is
    served in strict mode; elsewhere each trace is decided by its own rows'
    links (``TracePageRecordingGate``). The probe and the read share one wall
    (``FEED_RECORDING_GATE_WALL_MS``). Where ``organization`` is ``None``
    nothing is read and every trace is served with no URL at all.

    A read of the root spans that fails, or a probe or an evidence read that
    fails or runs out of time, raises ``TraceEvidenceUnavailable``, and a
    recording lookup that fails raises ``RecordingLookupUnavailable``: no
    verdict is reached, and the read it serves is unavailable rather than
    served.
    """
    # The evidence executor is looked up on the module, so a stand-in for it
    # is seen here.
    from tracer.services import simulation_recordings as recordings
    from tracer.services.clickhouse.read_budget import ReadDeadline

    project_id = str(project_id)
    keys = list(dict.fromkeys(str(trace_id) for trace_id in trace_ids if trace_id))
    span_rows = [span for span in spans if span.get("trace_id")]
    span_trace_ids = [str(span["trace_id"]) for span in span_rows]
    also_ids = [str(trace_id) for trace_id in also if trace_id]
    every = list(dict.fromkeys([*keys, *span_trace_ids, *also_ids]))
    if organization is None or not every:
        return _FeedRecordingGate(None, project_id, every)
    root_ids = list(dict.fromkeys([*keys, *also_ids]))
    try:
        roots = _get_root_spans_batch(root_ids, project_id, include_heavy=True)
    except Exception as exc:  # noqa: BLE001 - no verdict: the read is unavailable
        # No row is read, so no verdict is reached: the read is unavailable.
        raise recordings.TraceEvidenceUnavailable(
            "feed gate root read unavailable"
        ) from exc
    root_keys = set(keys)
    # One row per trace served or read in aggregate only, by its root span,
    # and one per other span served, each with its own attributes object: the
    # gate keeps each row's links by the object's identity.
    rows: list[tuple[str, Any]] = [
        *((trace_id, roots.get(trace_id)) for trace_id in keys),
        *zip(span_trace_ids, span_rows, strict=True),
        *(
            (trace_id, roots.get(trace_id))
            for trace_id in every
            if trace_id not in root_keys
        ),
    ]
    attributes = [_gate_row_attributes(span) for _, span in rows]
    metadata = [_span_field(span, "metadata") for _, span in rows]
    resources = [
        recordings.recording_resource_marks(_span_field(span, "resource_attrs"))
        for _, span in rows
    ]
    row_keys = [(project_id, trace_id) for trace_id, _ in rows]
    trace_keys = [(project_id, trace_id) for trace_id in every]
    memo: dict = {}
    deadline = ReadDeadline.start(FEED_RECORDING_GATE_WALL_MS)
    read = recordings.spans_may_link_a_call(
        organization, list(zip(attributes, metadata, resources, strict=True)), memo
    )
    if not read:
        # A trace marked only in the resource attributes of its spans names
        # nothing in its rows: one bounded probe of the traces finds it, and
        # is asked only where nothing else starts the read.
        read = bool(
            recordings.read_resource_marked_traces(
                trace_keys, execute=recordings.evidence_execute, deadline=deadline
            )
        )
    evidence = (
        recordings.read_trace_evidence(
            trace_keys,
            execute=recordings.evidence_execute,
            deadline=deadline,
            missing="strict",
            memo=memo,
        )
        if read
        else None
    )
    gate = recordings.TracePageRecordingGate(
        organization,
        attributes,
        row_keys,
        span_metadata=metadata,
        span_resources=resources,
        evidence=evidence,
        memo=memo,
    )
    return _FeedRecordingGate(gate, project_id, every)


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


def _root_unavailable_sides(root) -> list[str]:
    """The sides of a hydrated CH root span whose full content could not be
    read (its column then holds only the stored preview). Anything that is
    not a hydrated span (no root, a stand-in without ``content_state``) has
    none."""
    if root is None or not isinstance(getattr(root, "content_state", None), tuple):
        return []
    return unavailable_sides(root)


def _root_column_display(root, side: str):
    """A root span's ``input`` / ``output`` column for display. A side whose
    full content could not be read is shown behind the fixed marker, never
    as if the preview were the content."""
    value = getattr(root, side, None)
    if value is None or side not in _root_unavailable_sides(root):
        return value
    return CSV_UNAVAILABLE_PREFIX + (_safe_str(value) or "")


def _root_side_text(root, side: str) -> str | None:
    """A root span's display text for ``side``: the typed ``<side>.value``
    attribute when present, else the column (marked when only a preview)."""
    text = (root.attrs_string or {}).get(f"{side}.value")
    if text is None and getattr(root, side, None) is not None:
        text = _safe_str(_root_column_display(root, side))
    return text


def _ch_trace_preview(trace_id: str, project_id: str) -> TracePreview | None:
    """``TracePreview`` for a trace hydrated from its CH root span — the sole
    source post-cutover (no PG ``Trace`` row). Input/output prefer the typed
    ``input.value``/``output.value`` attrs, falling back to the span's raw
    input/output payload, matching the pass-reel precedence so the same trace
    renders identically across surfaces. ``None`` if the trace has no CH root.
    A column side whose full content could not be read is shown behind the
    fixed marker (``CSV_UNAVAILABLE_PREFIX``).

    ``project_id`` is the cluster's project: a trace id can exist in several
    projects and organizations, and the preview must show this project's copy.
    """
    if not trace_id:
        return None
    root = _get_root_span(str(trace_id), project_id)
    if root is None:
        return None
    return TracePreview(
        trace_id=str(trace_id),
        input=_root_side_text(root, "input"),
        output=_root_side_text(root, "output"),
    )


class _CHTraceShim:
    """Trace-like view backed by the CH root span, for post-cutover traces
    that have no PG ``Trace`` row. Exposes the attributes the row / rep
    builders read (``id``, ``created_at``, ``input``, ``output``). They only
    display ``input`` / ``output``: a side whose full content could not be
    read carries the fixed marker."""

    __slots__ = ("id", "created_at", "input", "output")

    def __init__(self, trace_id: str, root):
        self.id = trace_id
        self.created_at = getattr(root, "start_time", None)
        self.input = _root_column_display(root, "input")
        self.output = _root_column_display(root, "output")


def _resolve_member_traces(
    trace_ids: list[str],
    project_id: str | None = None,
    *,
    include_unavailable: bool = False,
    ids_only: bool = False,
) -> dict:
    """``{trace_id: trace-like}`` for cluster members, hydrated from the CH
    root span. Post-cutover traces are CH-only (no PG ``Trace`` row), so the
    root span is the sole source for the attrs the row/rep builders read
    (``id``, ``created_at``, ``input``, ``output``). Members with no root span
    in CH are omitted for legacy callers. Omega can keep an unavailable row
    with null content, so a valid finding is not silently erased from a page.

    ``project_id`` (optional) is forwarded so the underlying root read prunes
    by primary-key prefix — see ``_get_root_spans_batch``.

    With ``ids_only`` (``project_id`` required) only the keys hold and every
    value is ``None``: the read takes root ids, not root content
    (``_get_root_ids_batch``), for a caller that needs only which members
    get a row.
    """
    if ids_only:
        if project_id is None:
            raise ValueError("an ids-only member read needs the project")
        ids = [str(t) for t in trace_ids if t]
        rooted = _get_root_ids_batch(ids, project_id)
        return {tid: None for tid in ids if include_unavailable or tid in rooted}
    return _member_traces_and_roots(
        trace_ids, project_id, include_unavailable=include_unavailable
    )[0]


def _member_traces_and_roots(
    trace_ids: list[str],
    project_id: str | None = None,
    *,
    include_unavailable: bool = False,
) -> tuple[dict, dict]:
    """``(traces, roots)``: ``_resolve_member_traces``'s trace-likes and the
    CH root spans, by trace id, they were built from."""
    ids = [str(t) for t in trace_ids if t]
    if not ids:
        return {}, {}
    roots = _get_root_spans_batch(ids, project_id)
    out: dict = {}
    for tid in ids:
        root = roots.get(tid)
        if root is not None or include_unavailable:
            out[tid] = _CHTraceShim(tid, root)
    return out, roots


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
    session_ids: list[str],
    project_id: str,
    *,
    resolved: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """{session_id: [trace_ids, newest first]} for sessions in one project.

    Membership and root start times both come from ClickHouse, scoped to
    the issue's project. A trace may belong to more than one session.
    """
    if not session_ids:
        return {}
    with get_reader() as reader:
        # The list has already expanded every session for user counts. Rank
        # only the sessions needed to represent clusters without direct traces.
        sid_to_trace_ids = (
            reader.session_trace_ids_map(project_id, session_ids)
            if resolved is None
            else {sid: resolved.get(sid, []) for sid in session_ids}
        )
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


def _issue_eval_members(
    cluster_id: str, project_id: str
) -> tuple[list[str], list[str], dict[str, str]]:
    """``(trace_ids, session_ids, rep_map)`` the issue-wide eval score covers:
    every member trace plus each session member's latest trace
    (``rep_map``, ``_session_rep_trace_map``), and every member session."""
    member_trace_ids, member_session_ids = _cluster_member_ids(cluster_id, project_id)
    rep_map = _session_rep_trace_map(member_session_ids, project_id)
    return member_trace_ids + list(rep_map.values()), member_session_ids, rep_map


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
    """Bucket current occurrences; Omega uses report recorded time."""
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
    return [
        EventsOverTimePoint(
            date=row["bucket"].isoformat() if row["bucket"] else "",
            errors=row["errors"],
            passing=0,
            users=0,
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
    project) pins the root read so its FINAL scan prunes by primary-key prefix.

    A root whose input column is only the stored preview (its full content
    could not be read) and that has no ``input.value`` attribute is left out
    of the corpora and logged: a preview is never grouped as the input."""
    roots = _get_root_spans_batch(trace_ids, project_id)
    out: dict[str, str] = {}
    skipped_unavailable: list[str] = []
    for tid, root in roots.items():
        attr_text = (root.attrs_string or {}).get("input.value")
        if not attr_text and "input" in _root_unavailable_sides(root):
            skipped_unavailable.append(str(tid))
            continue
        text = attr_text or root.input or ""
        if text:
            out[str(tid)] = str(text)
    if skipped_unavailable:
        logger.warning(
            "feed_topic_input_skipped_content_unavailable",
            project_id=str(project_id),
            trace_ids=skipped_unavailable[:20],
            trace_count=len(skipped_unavailable),
            reason="root input full content unavailable",
        )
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

    # Lazy import: scan_clustering pulls the ClickHouse vector client,
    # which shouldn't load on every feed-query import; fail open on overview reads
    # if optional vector dependencies are unavailable.
    try:
        from tracer.queries.scan_baseline import (
            find_success_trace_baseline,
            get_cluster_trace_embeddings,
        )
    except ImportError:
        logger.warning(
            "feed_passing_baseline_import_failed",
            cluster_id=cluster_id,
            project_id=project_id,
            exc_info=True,
        )
        return []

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


_PATTERN_SAMPLE_SIZE = 1000


def _insight_distinctive_topic(
    cluster_id: str,
    project_id: str,
    trace_ids: list[str],
    baseline_ids: list[str],
    *,
    pool_size: int | None = None,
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
    failing_evidence = (
        f"{len(fail_texts)} sampled of {pool_size} traces"
        if pool_size is not None and pool_size > len(trace_ids)
        else f"{len(fail_texts)} traces"
    )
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
            "failing": failing_evidence,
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
    fail_totals: dict,
    baseline_totals: dict,
    metric: str,
    *,
    sample_size: int | None = None,
    pool_size: int | None = None,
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
    failing_evidence = (
        f"{len(fail_vals)} sampled of {pool_size} traces"
        if pool_size is not None and sample_size is not None and pool_size > sample_size
        else f"{len(fail_vals)} traces"
    )
    evidence = {
        "test": "KS two-sample",
        "p_value": round(float(ks.pvalue), 4),
        "ks_stat": round(float(ks.statistic), 3),
        "fail_median": round(fail_med, 1),
        "baseline_median": round(base_med, 1),
        "failing": failing_evidence,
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

    Only ``project_id``'s reports count (see ``_insight_missing_tool``). Each
    moment keeps the trace it is read from, for the recording gate."""
    if not trace_ids or not project_id:
        return []
    rows = TraceInvestigationKeyMoment.objects.filter(
        report__project_id=project_id,
        report__trace_id__in=trace_ids,
        report__is_current=True,
        report__deleted=False,
        deleted=False,
    ).values_list("kevinified", "verbatim", "report__trace_id")
    seen: set = set()
    out: list[KeyMoment] = []
    for kevinified, verbatim, trace_id in rows:
        if not kevinified or kevinified in seen:
            continue
        seen.add(kevinified)
        out.append(
            KeyMoment(
                kevinified=kevinified,
                verbatim=verbatim or "",
                trace_id=str(trace_id) if trace_id else None,
            )
        )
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
    pool = sorted(set(trace_ids))
    sample_ids = (
        random.Random(cluster_id).sample(pool, _PATTERN_SAMPLE_SIZE)
        if len(pool) > _PATTERN_SAMPLE_SIZE
        else pool
    )
    pool_size = len(pool)

    baseline_ids = _passing_baseline_trace_ids(cluster_id, project_id, exclude=pool)

    # Shared builders (both sources) compare vs the KNN-passing baseline.
    candidates: list[PatternInsight | None] = [
        _insight_distinctive_topic(
            cluster_id,
            project_id,
            sample_ids,
            baseline_ids,
            pool_size=pool_size,
        ),
    ]
    if baseline_ids:
        # The same per-trace aggregate supplies both latency and token counts.
        fail_totals = _get_trace_totals_batch(sample_ids, project_id)
        baseline_totals = _get_trace_totals_batch(baseline_ids, project_id)
        for metric in ("latency", "tokens"):
            candidates.append(
                _insight_distribution_shift(
                    fail_totals,
                    baseline_totals,
                    metric,
                    sample_size=len(sample_ids),
                    pool_size=pool_size,
                )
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


def _get_root_spans_batch(
    trace_ids: list[str], project_id: str | None = None, *, include_heavy: bool = False
) -> dict:
    """Return {trace_id_str: CHSpan} -- latest root span per trace.

    ``project_id`` (optional, single tenant) pins the CH read so the root-span
    FINAL scan prunes by primary-key prefix instead of relying on the trace_id
    bloom alone — on a large tenant an unscoped batch reads hundreds of granules
    across every part. Pass it wherever the caller knows the traces' project.

    The read is lean unless ``include_heavy``: ``attributes_extra`` and
    ``resource_attrs`` come back as '' (``roots_by_trace_ids``). The recording
    gate reads them (``_feed_recording_gate``).
    """
    if not trace_ids:
        return {}
    with get_reader() as reader:
        spans = reader.roots_by_trace_ids(
            [str(t) for t in trace_ids],
            project_id=project_id,
            include_heavy=include_heavy,
        )
    out: dict = {}
    # CH orders by (trace_id, start_time, id) ASC; we want the latest root
    # per trace_id, so a pass that always overwrites keeps the newest.
    for span in spans:
        out[str(span.trace_id)] = span
    return out


def _get_root_ids_batch(trace_ids: list[str], project_id: str) -> set[str]:
    """The traces of ``trace_ids`` with a root span in ``project_id``, read as
    ids only (``root_ids_by_trace_ids``): the roots ``_get_root_spans_batch``
    finds, without their content."""
    if not trace_ids:
        return set()
    with get_reader() as reader:
        return set(
            reader.root_ids_by_trace_ids([str(t) for t in trace_ids], [str(project_id)])
        )


def _get_trace_totals(
    trace_id: str,
    project_id: str,
) -> tuple[int | None, int | None, int | None]:
    """Return (latency_ms, prompt_tokens, completion_tokens) for a trace.

    Latency is the root span's latency and tokens are summed across spans.
    Single-trace convenience -- uses _get_trace_totals_batch under the
    hood so the CH query shape is identical.
    """
    totals = _get_trace_totals_batch([str(trace_id)], project_id)
    return totals.get(str(trace_id), (None, None, None))


def _get_trace_totals_batch(
    trace_ids: list[str], project_id: str | None = None
) -> dict:
    """Return {trace_id_str: (latency, prompt, completion)} aggregated from spans.

    Root-span latency and summed tokens, computed CH-side — three ints per
    trace come back, not the span payloads.
    ``project_id`` (optional) prunes the scan by primary-key prefix.
    """
    if not trace_ids:
        return {}
    with get_reader() as reader:
        return reader.totals_by_trace_ids(
            [str(t) for t in trace_ids], [project_id] if project_id else None
        )


def _get_trace_costs_batch(
    trace_ids: list[str], project_id: str | None = None
) -> dict[str, float | None]:
    """Return {trace_id_str: summed_cost_or_none} aggregated from spans."""
    if not trace_ids:
        return {}
    with get_reader() as reader:
        costs: dict[str, float | None] = reader.cost_by_trace_ids(
            [str(t) for t in trace_ids], [project_id] if project_id else None
        )
        return costs


_SPAN_EVAL_SCORE_Q = Q(target_type=EvalTargetType.SPAN)
# Shown for a metric with nothing to measure, so an empty window is not read as 0.
_NO_DATA = "—"


def eval_issue_rows_q(cluster: TraceErrorGroup | None) -> Q | None:
    """The EvalLogger rows an eval issue is about: its own eval config at its
    own unit. None for scanner/Omega issues (any eval may explain them)."""
    if cluster is None or cluster.source != ClusterSource.EVAL:
        return None
    q = Q()
    if cluster.eval_target_type:
        q &= Q(target_type=cluster.eval_target_type)
    if cluster.eval_config_id:
        q &= Q(custom_eval_config_id=cluster.eval_config_id)
    return q or None


def _cluster_eval_score_q(cluster: TraceErrorGroup | None) -> Q:
    """Which EvalLogger rows score a cluster's member traces.

    Scanner and Omega issues average span-level evals. An eval issue is scored
    by its own eval at its own unit (``eval_issue_rows_q``). Session-target
    rows have no trace FK, so for a session issue the trace-keyed reads find
    nothing and the scoped ``_avg_session_eval_score`` / session judge supply
    the score.
    """
    own = eval_issue_rows_q(cluster)
    if own is None or cluster is None or not cluster.eval_target_type:
        return _SPAN_EVAL_SCORE_Q
    return own


def _get_trace_score(trace_id: str, project_id: str | None) -> float | None:
    """Average EvalLogger score across span-level evals on the trace.

    PR3: target_type='span' keeps this average comparable to its pre-row_type
    behaviour. Trace-level evals (PR4) are a different semantic unit (one
    per trace, not per span); their score should surface separately.

    Bool-typed evals contribute via EVAL_SCORE_EXPR (0/1) — sim/voice
    clusters need this or output_bool-only evals silently score 0.

    Only ``project_id``'s eval rows count (see ``_project_eval_rows``).
    """
    return (
        _project_eval_rows(project_id)
        .filter(trace_id=trace_id, target_type="span")
        .aggregate(avg=Avg(EVAL_SCORE_EXPR))["avg"]
    )


def _get_trace_scores_batch(
    trace_ids: list[str],
    score_q: Q = _SPAN_EVAL_SCORE_Q,
    *,
    project_id: str | None,
) -> dict:
    """Return {trace_id_str: avg eval score}; bool counted as 0/1.

    Only ``project_id``'s eval rows count (see ``_project_eval_rows``).
    """
    if not trace_ids:
        return {}
    rows = (
        _project_eval_rows(project_id)
        .filter(score_q, trace_id__in=trace_ids)
        .values("trace_id")
        .annotate(avg=Avg(EVAL_SCORE_EXPR))
        .filter(avg__isnull=False)
    )
    return {str(r["trace_id"]): r["avg"] for r in rows}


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
    """Read only attributed spans that can appear in the bounded reel, keyed
    by ``(trace_id, span_id)`` as the reel looks a span up.

    Each is read with what the recording gate reads of a row besides what
    the reel serves: its typed attributes, ``attributes_extra`` and metadata
    (``_feed_recording_gate``). A read that fails raises
    ``TraceEvidenceUnavailable``: the gate counts each span as a row of its
    trace, so no verdict is reached, and the read it serves is unavailable
    rather than served."""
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
                        include_heavy=True,
                        columns=[
                            "id",
                            "trace_id",
                            "name",
                            "operation_name",
                            "attrs_string",
                            "attrs_number",
                            "attrs_bool",
                            "attributes_extra",
                            "metadata",
                            "input",
                            "output",
                        ],
                    )
                )
    except Exception as exc:  # noqa: BLE001 - no verdict: the read is unavailable
        from tracer.services import simulation_recordings as recordings

        logger.warning("omega_reel_span_context_unavailable", exc_info=True)
        # The gate counts each span as a row of its trace, so with none read
        # no verdict is reached: the read is unavailable.
        raise recordings.TraceEvidenceUnavailable(
            "feed attributed span read unavailable"
        ) from exc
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
            # A side whose full content could not be read holds only its
            # stored preview: it is never shown as the recorded value. The
            # typed attribute still is; without one the side is marked.
            flagged = unavailable_sides(context)
            unavailable: list[str] = []
            if input_value is None:
                if "input" in flagged:
                    unavailable.append("input")
                elif context.get("input") not in (None, "", "null"):
                    input_value = context["input"]
            if output_value is None:
                if "output" in flagged:
                    unavailable.append("output")
                elif context.get("output") not in (None, "", "null"):
                    output_value = context["output"]
            step_unavailable = (
                {CONTENT_UNAVAILABLE_KEY: unavailable} if unavailable else {}
            )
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
                    **step_unavailable,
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


def trace_judge(
    trace_id: str,
    project_id: str | uuid.UUID | None,
    *,
    rows_q: Q | None = None,
) -> tuple[str | None, float | None]:
    """The evaluator's reasoning + score for this trace — the lowest-scoring
    eval (the one explaining the failure), so the reason and the score badge
    refer to the SAME eval. (None, None) for scanner traces with no eval rows.
    Powers the eval-cluster I/O panel's judge-reason card.

    Only ``project_id``'s eval rows are ranked (see ``_project_eval_rows``);
    pass the issue's own project. ``rows_q`` (``eval_issue_rows_q``) limits
    the ranking to an eval issue's own eval."""
    rows = _project_eval_rows(project_id)
    if rows_q is not None:
        rows = rows.filter(rows_q)
    row = (
        rows.filter(trace_id=trace_id, deleted=False)
        .exclude(eval_explanation__isnull=True)
        .exclude(eval_explanation="")
        .annotate(_score=EVAL_SCORE_EXPR)
        # NULLS LAST: a scored eval outranks an explanation-only (null-score)
        # eval on every backend, not just Postgres.
        .order_by(F("_score").asc(nulls_last=True))
        .values("eval_explanation", "_score")
        .first()
    )
    if not row:
        return None, None
    return row["eval_explanation"], row["_score"]


def _trace_judges_batch(
    trace_ids: list[str],
    *,
    project_id: str | None,
    rows_q: Q | None = None,
) -> dict[str, tuple[str | None, float | None]]:
    """Batch form of trace_judge — one query for the whole rep-trace page
    instead of one per trace. Lowest-scoring eval wins per trace (ordering
    guarantees the first row seen per trace_id is the explainer). Only
    ``project_id``'s eval rows are ranked."""
    if not trace_ids:
        return {}
    eval_rows = _project_eval_rows(project_id)
    if rows_q is not None:
        eval_rows = eval_rows.filter(rows_q)
    rows = (
        eval_rows.filter(trace_id__in=trace_ids, deleted=False)
        .exclude(eval_explanation__isnull=True)
        .exclude(eval_explanation="")
        .annotate(_score=EVAL_SCORE_EXPR)
        # NULLS LAST per trace_judge: scored eval outranks null-score eval.
        .order_by("trace_id", F("_score").asc(nulls_last=True))
        .values_list("trace_id", "eval_explanation", "_score")
    )
    out: dict[str, tuple[str | None, float | None]] = {}
    for tid, explanation, score in rows:
        out.setdefault(str(tid), (explanation, score))
    return out


def _session_judges_batch(
    session_ids: list[str],
    *,
    project_id: str | None,
    rows_q: Q | None = None,
) -> dict[str, tuple[str | None, float | None]]:
    """Session twin of ``_trace_judges_batch`` — session-target EvalLogger
    rows anchor to trace_session (trace FK NULL), so the per-trace lookup
    never sees them. Keyed by session_id. Only ``project_id``'s eval rows
    are ranked."""
    if not session_ids:
        return {}
    eval_rows = _project_eval_rows(project_id)
    if rows_q is not None:
        eval_rows = eval_rows.filter(rows_q)
    rows = (
        eval_rows.filter(trace_session_id__in=session_ids, deleted=False)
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
    session_ids: list[str],
    *,
    project_id: str | uuid.UUID | None,
    rows_q: Q | None = None,
) -> float | None:
    """Average session-target eval score over the given sessions
    (bool counted 0/1 via EVAL_SCORE_EXPR). Only ``project_id``'s eval
    rows count."""
    if not session_ids:
        return None
    rows = _project_eval_rows(project_id)
    if rows_q is not None:
        rows = rows.filter(rows_q)
    return rows.filter(
        trace_session_id__in=session_ids, target_type=EvalTargetType.SESSION
    ).aggregate(avg=Avg(EVAL_SCORE_EXPR))["avg"]


def _build_representative_trace(
    trace: "_CHTraceShim",
    has_issues: bool,
    pass_reel: list[dict] | None = None,
    highlight_terms: list[str] | None = None,
    *,
    root: CHSpan | None = None,
    totals: tuple[int | None, int | None, int | None] | None = None,
    score: float | None = None,
    investigation_report: TraceInvestigationReport | None = None,
    selected_receipts: list | None = None,
    selected_findings: list | None = None,
    span_context: dict | None = None,
    judge: tuple[str | None, float | None] | None = None,
    _prefetched: bool = False,
    project_id: str | None = None,
) -> RepresentativeTrace:
    """Turn a Trace into a RepresentativeTrace dataclass.

    The single-trace fallbacks (root span, eval score, judge, report) read
    only ``project_id`` (the cluster's project); without it they stay None,
    since the same trace id can exist in another project or organization.

    Prefetched values (``root``, ``totals``, ``score``, ``investigation_report``)
    can be supplied by ``_fetch_representative_traces`` to avoid the per-
    trace round-trips. Pass ``_prefetched=True`` to skip the single-trace
    fallbacks even when a prefetched value is missing (i.e. genuine None
    rather than "not provided").

    ``highlight_terms`` should come from ``_cluster_highlight_terms`` — a
    TF-IDF ranking computed once per cluster — so every trace in the same
    cluster lights up the same distinctive words.
    """
    trace_id_str = str(trace.id)

    if not _prefetched and root is None and project_id:
        root = _get_root_span(trace_id_str, project_id)
    if not _prefetched and totals is None and project_id:
        totals = _get_trace_totals(trace_id_str, project_id)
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
        # to the raw span payload when the typed attr is absent (marked when
        # its full content could not be read).
        input_text = _root_side_text(root, "input")
        output_text = _root_side_text(root, "output")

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
    judge_q: Q | None = None,
    sources: _CardSources | None = None,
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

    ``sources``, where given, is filled with what the cards serve that is
    read from more than a card's own root span (``_CardSources``), for the
    recording gate. A read of the attributed spans of an Omega issue that
    fails raises ``TraceEvidenceUnavailable`` (``_finding_span_context``).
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
    session_traces: dict[str, list[str]] = {}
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
        units = _member_units(qs)
        unit_rows = list(units[:limit] if limit else units)
        member_session_ids = [
            str(u["unit"]) for u in unit_rows if u["trace_id"] is None
        ]
        # A session is represented by its latest trace
        # (``_session_rep_trace_map``); all its traces are kept for the
        # recording gate of its judge reason.
        session_traces = _session_traces_map(member_session_ids, project_id)
        rep_map = {sid: tids[0] for sid, tids in session_traces.items()}
        ordered_ids = []
        seen_ids: set = set()
        for u in unit_rows:
            if u["trace_id"] is not None:
                tid = str(u["trace_id"])
            else:
                tid = rep_map.get(str(u["unit"]))
                if not tid:
                    continue
                session_by_trace[tid] = str(u["unit"])
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            ordered_ids.append(tid)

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
    scores = _get_trace_scores_batch(trace_ids, score_q, project_id=project_id)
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
    judges = _trace_judges_batch(trace_ids, project_id=project_id, rows_q=judge_q)
    session_judges = _session_judges_batch(
        list(session_by_trace.values()), project_id=project_id, rows_q=judge_q
    )
    if sources is not None:
        sources.spans.update(span_context)
        for tid in trace_ids:
            sid = session_by_trace.get(tid)
            # The card's judge reason is its session's evaluation
            # (``_judge_for``), read across every trace of the session.
            if sid and sid in session_judges:
                sources.session_traces[tid] = session_traces.get(sid) or [tid]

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
            root=roots.get(str(trace.id)),
            totals=totals.get(str(trace.id)),
            score=_score_for(str(trace.id)),
            investigation_report=reports.get(str(trace.id)),
            selected_findings=(
                findings_by_trace.get(str(trace.id), [])
                if findings_by_trace is not None
                else None
            ),
            # Keyed by ``(trace_id, span_id)``, as the reel looks a span up.
            span_context={
                key: row for key, row in span_context.items() if key[0] == str(trace.id)
            },
            judge=_judge_for(str(trace.id)),
            _prefetched=True,
            project_id=project_id,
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
    organization: Any = None,
) -> OverviewResponse | None:
    """Full Overview tab payload for a cluster.

    ``rep_limit`` caps the representative-trace cards — full membership
    lives in the Traces tab, which paginates properly. Building a card is
    the expensive part (CH root span + totals + judges per trace), so
    shipping all members made big clusters crawl.

    What the tab serves of a trace is served under the recording gate of
    its traces in ``organization`` (``_feed_recording_gate``): each card by
    its own trace, the attributed spans its Omega steps preview counted as
    rows of it, its pass reel by the passing trace as well, a session's
    judge reason by every trace of the session as well, and each pattern
    summary key moment by the trace it is read from. A withheld trace, and
    every trace where ``organization`` is ``None``, is served in strict
    mode, with no URL at all (``_FeedRecordingGate.card``). A read of those
    attributed spans that fails raises ``TraceEvidenceUnavailable``, as a
    read of the gate does: no verdict is reached, and the tab is unavailable
    rather than served.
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

    events_over_time = _fetch_events_over_time(cluster_id, project_id=project_id)
    pattern_summary = _fetch_pattern_summary(cluster_id, project_id)
    sources = _CardSources()
    representative_traces = _fetch_representative_traces(
        cluster_id,
        project_id,
        limit=rep_limit,
        pass_reel=pass_reel,
        highlight_terms=highlight_terms,
        score_q=_cluster_eval_score_q(cluster),
        judge_q=eval_issue_rows_q(cluster),
        sources=sources,
    )

    pass_trace_id = str(cluster.success_trace_id) if cluster.success_trace_id else None
    gate = _feed_recording_gate(
        organization,
        project_id,
        [
            pass_trace_id,
            *(card.id for card in representative_traces),
            *(moment.trace_id for moment in pattern_summary.key_moments),
        ],
        spans=sources.spans.values(),
        also=[tid for tids in sources.session_traces.values() for tid in tids],
    )
    for card in representative_traces:
        gate.card(card, pass_trace_id, sources.session_traces.get(card.id, ()))
    gate.key_moments(pattern_summary.key_moments)

    return OverviewResponse(
        events_over_time=events_over_time,
        pattern_summary=pattern_summary,
        representative_traces=representative_traces,
        representative_total=member_total or 0,
        voice_provider=voice_provider_for_project(cluster.project_id),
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
    session_q: Q | None = None,
    listed: tuple[list[str], dict[str, str]] | None = None,
) -> TracesAggregates:
    """Compute per-cluster aggregates for the Traces tab stat bar.

    ``avg_score`` and ``avg_turns`` are ``None`` when nothing was measured, so
    the UI can show "no data" instead of a fake zero. The counts, latency and
    turns cover the traces that get a row (``listed``, else
    ``_member_traces_listed``), so ``total_traces`` is the tab's unsearched
    ``total``; ``avg_score`` is the issue-wide score the sidebar shows
    (``_issue_avg_eval_score`` over ``_issue_eval_members``).
    """
    score_trace_ids, score_session_ids, _ = _issue_eval_members(cluster_id, project_id)
    avg_score = _issue_avg_eval_score(
        score_trace_ids,
        score_session_ids,
        project_id=project_id,
        score_q=score_q,
        rows_q=session_q,
    )
    if avg_score is not None:
        avg_score = round(avg_score, 4)

    trace_ids, _ = listed or _member_traces_listed(cluster_id, project_id)
    if not trace_ids:
        return TracesAggregates(avg_score=avg_score)

    total_traces = len(trace_ids)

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

    # Latency percentiles: root-span latency per trace via CH batch helper.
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
        avg_score=avg_score,
        p50_latency=p50,
        p95_latency=p95,
        avg_turns=avg_turns,
    )


# Traces tab: ids per ClickHouse prefilter or root-id statement (about 40 KB),
# and candidate roots per confirmation read (the size of a page read).
_TRACE_SEARCH_PREFILTER_CHUNK = 1000
_TRACE_SEARCH_CONFIRM_BATCH = 200


def _row_input_text(root: Any, trace: Any) -> str | None:
    """The input text a Traces tab row shows, before its recording gate."""
    input_text = None
    if root:
        # CHSpan typed-Map string attrs live in attrs_string. Voice
        # conversation roots: fall back to the first caller utterance.
        attrs = root.attrs_string or {}
        input_text = attrs.get("input.value") or _conversation_utterance(attrs)
    if not input_text:
        input_text = _trace_input_str(trace)
    return input_text


def _member_page_traces(
    base: QuerySet, *, omega: bool, project_id: str, units: slice
) -> tuple[list[str], dict[str, str], int]:
    """``(trace_ids, session_by_trace, total)`` for the ``units`` slice of the
    issue's members, newest first: Omega's distinct traces, or legacy/eval
    units (a trace, or a session shown by its latest trace), each trace once.
    ``total`` counts every unit, whether or not it gets a row."""
    session_by_trace: dict[str, str] = {}
    every_unit = units == slice(None)
    if omega:
        distinct_traces = (
            base.filter(trace_id__isnull=False)
            .order_by()
            .values("trace_id")
            .annotate(latest=Max("occurrence_at"))
            .order_by("-latest", "trace_id")
        )
        trace_ids = [str(row["trace_id"]) for row in distinct_traces[units]]
        total = len(trace_ids) if every_unit else distinct_traces.count()
        return trace_ids, session_by_trace, total

    # Legacy/eval unit: a trace, or a session shown by its latest trace.
    member_units = _member_units(base)
    page_units = list(member_units[units])
    total = len(page_units) if every_unit else member_units.count()
    page_session_ids = [str(u["unit"]) for u in page_units if u["trace_id"] is None]
    rep_map = _session_rep_trace_map(page_session_ids, project_id)
    trace_ids = []
    seen: set = set()
    for u in page_units:
        if u["trace_id"] is not None:
            tid = str(u["trace_id"])
        else:
            tid = rep_map.get(str(u["unit"]))
            if not tid:
                continue
            session_by_trace[tid] = str(u["unit"])
        if tid in seen:
            continue
        seen.add(tid)
        trace_ids.append(tid)
    return trace_ids, session_by_trace, total


def _search_member_traces(
    trace_ids: list[str],
    search: str,
    *,
    project_id: str,
    need: int,
) -> tuple[list[str], bool]:
    """``(matches, exact)``: the traces of ``trace_ids`` (the traces that get
    a row, ``_member_traces_listed``), in order, whose row matches
    ``search``, and whether that is every match.

    A match is a case-insensitive substring of the trace id, or of the
    strict-mode text (``strict_mode_value``) of the row's input
    (``_row_input_text``), so text a withheld row leaves out never matches.
    ClickHouse narrows the candidates (``root_trace_ids_matching``, a
    superset); each text candidate's root is read here to confirm it.
    Members are walked in order and the walk stops once ``need`` matches are
    found (``exact`` is then ``False``), so the search reads the content of
    no more roots than the page it serves needs.
    """
    from tracer.services.simulation_recordings import strict_mode_value

    needle = search.lower()
    matched: list[str] = []
    pending: list[str] = []
    by_id: set[str] = set()

    def confirm(batch: list[str]) -> None:
        traces, roots = _member_traces_and_roots(
            [tid for tid in batch if tid not in by_id],
            project_id,
            include_unavailable=True,
        )
        for tid in batch:
            if tid in by_id:
                matched.append(tid)
                continue
            text = _row_input_text(roots.get(tid), traces[tid])
            served = strict_mode_value(text) if text else None
            if served and needle in str(served).lower():
                matched.append(tid)

    for start in range(0, len(trace_ids), _TRACE_SEARCH_PREFILTER_CHUNK):
        chunk = trace_ids[start : start + _TRACE_SEARCH_PREFILTER_CHUNK]
        chunk_by_id = {tid for tid in chunk if needle in tid.lower()}
        by_id |= chunk_by_id
        rest = [tid for tid in chunk if tid not in chunk_by_id]
        candidates: set[str] = set()
        if rest:
            with get_reader() as reader:
                candidates = {
                    str(tid)
                    for tid in reader.root_trace_ids_matching(
                        rest, search, project_id=project_id
                    )
                }
        pending.extend(tid for tid in chunk if tid in chunk_by_id or tid in candidates)
        last_chunk = start + _TRACE_SEARCH_PREFILTER_CHUNK >= len(trace_ids)
        # Leftover candidates wait for the next chunk's, so a rare needle
        # still confirms in full batches.
        while len(pending) >= _TRACE_SEARCH_CONFIRM_BATCH or (last_chunk and pending):
            batch = pending[:_TRACE_SEARCH_CONFIRM_BATCH]
            del pending[:_TRACE_SEARCH_CONFIRM_BATCH]
            confirm(batch)
            if len(matched) >= need and (pending or not last_chunk):
                return matched, False
    return matched, True


def _member_traces_with_rows(trace_ids: list[str], project_id: str) -> list[str]:
    """The legacy/eval traces of ``trace_ids``, in order, that get a row
    (``_resolve_member_traces``), read as root ids only, in batches."""
    kept: list[str] = []
    for start in range(0, len(trace_ids), _TRACE_SEARCH_PREFILTER_CHUNK):
        batch = trace_ids[start : start + _TRACE_SEARCH_PREFILTER_CHUNK]
        traces = _resolve_member_traces(batch, project_id, ids_only=True)
        kept.extend(tid for tid in batch if tid in traces)
    return kept


def _issue_members(cluster_id: str, project_id: str) -> QuerySet:
    """The issue's current members, newest first."""
    return (
        _members_with_occurrence_time()
        .filter(cluster__cluster_id=cluster_id, cluster__project_id=project_id)
        # Raw ``trace_id``/``trace_session_id`` only; traces hydrate from CH.
        .order_by("-occurrence_at")
    )


def _member_traces_listed(
    cluster_id: str, project_id: str
) -> tuple[list[str], dict[str, str]]:
    """``(trace_ids, session_by_trace)``: every trace of the issue that gets
    a Traces tab row, newest first, each once (every Omega trace; legacy/eval
    ones through ``_member_traces_with_rows``)."""
    omega = _is_omega_group(cluster_id, project_id)
    trace_ids, session_by_trace, _ = _member_page_traces(
        _issue_members(cluster_id, project_id),
        omega=omega,
        project_id=project_id,
        units=slice(None),
    )
    if not omega:
        trace_ids = _member_traces_with_rows(trace_ids, project_id)
        kept = set(trace_ids)
        session_by_trace = {
            tid: sid for tid, sid in session_by_trace.items() if tid in kept
        }
    return trace_ids, session_by_trace


def _fetch_trace_rows(
    cluster_id: str,
    project_id: str,
    limit: int,
    offset: int,
    *,
    score_q: Q = _SPAN_EVAL_SCORE_Q,
    judge_q: Q | None = None,
    organization: Any = None,
    search: str = "",
    listed: tuple[list[str], dict[str, str]] | None = None,
) -> tuple[list[TracesListRow], int, bool]:
    """``(rows, total, total_exact)``: a page of the cluster's traces.

    ``listed`` is the caller's ``_member_traces_listed``, read here only
    when unset and needed.

    Each row's input is served under the recording gate of the page's traces
    in ``organization`` (``_feed_recording_gate``): in strict mode, with no
    URL at all, where its trace is withheld or ``organization`` is ``None``.
    The page and ``total`` cover only members that get a row
    (``_member_traces_listed``), with or without a search.
    With ``search``, the page and ``total`` are those of the matching traces
    (``_search_member_traces``) among the listed ones; the search stops one
    match past the page, and ``total`` is then a lower bound
    (``total_exact`` is ``False``).
    """
    base = _issue_members(cluster_id, project_id)
    omega = _is_omega_group(cluster_id, project_id)
    total_exact = True
    if not search and omega:
        # Every Omega member trace gets a row, so its units are its rows.
        page_trace_ids, session_by_trace, total = _member_page_traces(
            base,
            omega=omega,
            project_id=project_id,
            units=slice(offset, offset + limit),
        )
    else:
        matches, all_sessions = listed or _member_traces_listed(cluster_id, project_id)
        if search:
            matches, total_exact = _search_member_traces(
                matches, search, project_id=project_id, need=offset + limit + 1
            )
        total = len(matches)
        page_trace_ids = matches[offset : offset + limit]
        session_by_trace = {
            tid: all_sessions[tid] for tid in page_trace_ids if tid in all_sessions
        }
    rows = _build_trace_rows(
        page_trace_ids,
        project_id,
        session_by_trace=session_by_trace,
        omega=omega,
        score_q=score_q,
        judge_q=judge_q,
        organization=organization,
    )
    return rows, total, total_exact


def _build_trace_rows(
    page_trace_ids: list[str],
    project_id: str,
    *,
    session_by_trace: dict[str, str],
    omega: bool,
    score_q: Q,
    judge_q: Q | None,
    organization: Any,
) -> list[TracesListRow]:
    """The Traces tab rows of ``page_trace_ids``, in order, each input gated
    by the page's recording gate (``_feed_recording_gate``)."""
    # PG Trace where it exists, else CH-backed shim (post-cutover CH-only traces).
    traces_by_id = _resolve_member_traces(
        page_trace_ids, project_id, include_unavailable=omega
    )
    page_traces = [traces_by_id[t] for t in page_trace_ids if t in traces_by_id]
    if not page_traces:
        return []

    page_trace_ids = [str(t.id) for t in page_traces]
    session_judges = _session_judges_batch(
        list(session_by_trace.values()), project_id=project_id, rows_q=judge_q
    )

    # Pre-batch CH/PG lookups: one round-trip each.
    totals_by_trace = _get_trace_totals_batch(page_trace_ids, project_id)
    costs_by_trace = _get_trace_costs_batch(page_trace_ids, project_id)
    scores_by_trace = _get_trace_scores_batch(
        page_trace_ids, score_q, project_id=project_id
    )
    roots_by_trace = _get_root_spans_batch(page_trace_ids, project_id)
    reports_by_trace = _get_investigation_reports_batch(page_trace_ids, project_id)
    gate = _feed_recording_gate(organization, project_id, page_trace_ids)

    rows: list[TracesListRow] = []
    for trace in page_traces:
        tid = str(trace.id)

        latency, prompt, completion = totals_by_trace.get(tid, (None, None, None))
        tokens = (prompt or 0) + (completion or 0)
        score = scores_by_trace.get(tid)
        if score is None and tid in session_by_trace:
            judge = session_judges.get(session_by_trace[tid])
            score = judge[1] if judge else None
        input_text = _row_input_text(roots_by_trace.get(tid), trace)

        turns = None
        report = reports_by_trace.get(tid)
        if report:
            turns = report.turn_count

        rows.append(
            TracesListRow(
                id=tid,
                input=gate.value(input_text, tid),
                timestamp=trace.created_at,
                latency_ms=latency,
                tokens=tokens if tokens else None,
                cost=costs_by_trace.get(tid),
                score=score,
                turns=turns,
            )
        )

    return rows


def get_traces_tab(
    cluster_id: str,
    project_ids: list[str] | None = None,
    limit: int = 50,
    offset: int = 0,
    organization: Any = None,
    search: str = "",
) -> TracesTabResponse | None:
    """Full Traces tab payload, its rows gated in ``organization`` and
    narrowed by ``search`` (``_fetch_trace_rows``); the aggregates cover every
    trace that gets a row, whatever the search."""
    cluster = _cluster_qs_for_access(cluster_id, project_ids).first()
    if not cluster:
        return None

    project_id = str(cluster.project_id)
    score_q = _cluster_eval_score_q(cluster)
    rows_q = eval_issue_rows_q(cluster)
    # One ids-only read of the listed traces for the stat bar and the page.
    listed = _member_traces_listed(cluster_id, project_id)
    aggregates = _fetch_traces_aggregates(
        cluster_id, project_id, score_q=score_q, session_q=rows_q, listed=listed
    )
    rows, total, total_exact = _fetch_trace_rows(
        cluster_id,
        project_id,
        limit=limit,
        offset=offset,
        score_q=score_q,
        judge_q=rows_q,
        organization=organization,
        search=search,
        listed=listed,
    )
    return TracesTabResponse(
        aggregates=aggregates, traces=rows, total=total, total_exact=total_exact
    )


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
    trace_ids: list[str],
    score_q: Q = _SPAN_EVAL_SCORE_Q,
    *,
    project_id: str | uuid.UUID | None,
) -> float | None:
    """Average eval score over a list of traces; ``None`` when nothing scored.

    Uses EVAL_SCORE_EXPR so bool-only eval clusters (sim/voice) don't
    silently return 0 when output_bool is the only populated column. Only
    ``project_id``'s eval rows count.
    """
    if not trace_ids:
        return None
    return (
        _project_eval_rows(project_id)
        .filter(score_q, trace_id__in=trace_ids)
        .aggregate(avg=Avg(EVAL_SCORE_EXPR))["avg"]
    )


def _issue_avg_eval_score(
    trace_ids: list[str],
    session_ids: list[str],
    *,
    project_id: str | uuid.UUID | None,
    score_q: Q,
    rows_q: Q | None,
) -> float | None:
    """The issue-wide eval score of the Traces tab and the sidebar.

    Session issues have no span evals on their traces; their score lives on
    the session-target rows of ``session_ids`` instead.
    """
    score = _avg_eval_score(trace_ids, score_q, project_id=project_id)
    if score is None and session_ids:
        score = _avg_session_eval_score(
            session_ids, project_id=project_id, rows_q=rows_q
        )
    return score


# How long after it starts a trace may still arrive and count as arriving in the
# trends window: the lag the scan sweep allows
# (CHSpanReader._CANDIDATE_START_FLOOR).
_TRENDS_ARRIVAL_LAG = timedelta(days=7)


def _project_scope_total(
    project_id: str,
    source: str,
    start: datetime,
    end: datetime | None = None,
    *,
    omega: bool = False,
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
        #
        # Arrival time prunes nothing: spans is partitioned and sorted by start
        # time. The start-time floor keeps the read to the window's partitions;
        # it leaves out only traces that arrived more than the lag after they
        # started. No upper bound: a producer's clock may run ahead.
        start_floor = start - _TRENDS_ARRIVAL_LAG
        with get_reader() as reader:
            if end is not None:
                return reader.count_with_filters(
                    project_id=str(project_id),
                    created_at_half_open_range=(start, end),
                    start_time_gte=start_floor,
                    roots_only=True,
                )
            return reader.count_with_filters(
                project_id=str(project_id),
                created_at_gte=start,
                start_time_gte=start_floor,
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

    cur_numerator = len(set(cur_traces))
    prev_numerator = len(set(prev_traces))
    cur_err_rate = (100.0 * cur_numerator / cur_total) if cur_total else 0.0
    prev_err_rate = (100.0 * prev_numerator / prev_total) if prev_total else 0.0

    # Session clusters score on session-target eval rows, not span evals. A real
    # 0.0 average is a score, so fall back only on None.
    score_q = _cluster_eval_score_q(cluster)
    rows_q = eval_issue_rows_q(cluster)

    def _window_score(traces: list[str], sessions: list[str]) -> float | None:
        score = _avg_eval_score(traces, score_q, project_id=project_id)
        if score is not None:
            return score
        return _avg_session_eval_score(sessions, project_id=project_id, rows_q=rows_q)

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
    ect_rows_in_window = list(
        _members_with_occurrence_time()
        .filter(
            cluster__cluster_id=cluster_id,
            cluster__project_id=project_id,
            occurrence_at__gte=since,
        )
        .values_list("trace_id", "trace_session_id", "occurrence_at")
    )
    if ect_rows_in_window:
        # trace_id → list of bucket-dates (one ECT row may pair a trace
        # with multiple buckets; that's preserved 1:1 in the legacy join).
        # Use timezone.localtime to match Django's TruncDate semantics
        # (which converts to the active timezone before truncating —
        # otherwise UTC-side .date() can disagree with the err_rows /
        # pass_rows keys, breaking the day-bucket union below).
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

    users_by_day = {bucket: len(users) for bucket, users in users_by_day.items()}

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
    project_id: str | None = None,
) -> list[ScoreTrend]:
    """Per-CustomEvalConfig.name score sparkline over the last ``days``.

    Reads the members and eval rows the score cards read: members that fall in
    the window, scored by ``_cluster_eval_score_q``. Splits the window in half
    by membership occurrence time: first half = prev, second half = current.
    Daily sparkline is average ``output_float`` per day over the full window.
    """
    now = timezone.now()
    since = now - timedelta(days=days)
    midpoint = now - timedelta(days=days / 2)
    cur_trace_ids, cur_session_ids = _member_ids_in_window(
        cluster.cluster_id, midpoint, project_id=project_id
    )
    prev_trace_ids, prev_session_ids = _member_ids_in_window(
        cluster.cluster_id, since, midpoint, project_id=project_id
    )
    cur_trace_set = set(cur_trace_ids)
    prev_trace_set = set(prev_trace_ids)
    cur_session_set = set(cur_session_ids)
    prev_session_set = set(prev_session_ids)
    member_trace_ids = list(cur_trace_set | prev_trace_set)
    member_session_ids = list(cur_session_set | prev_session_set)
    if not member_trace_ids and not member_session_ids:
        return []

    # Trace and span members score by the issue's own eval; session members'
    # eval rows anchor to trace_session, not trace.
    member_q = Q(trace_id__in=member_trace_ids) & _cluster_eval_score_q(cluster)
    if member_session_ids:
        session_q = Q(trace_session_id__in=member_session_ids)
        own = eval_issue_rows_q(cluster)
        member_q |= session_q & own if own is not None else session_q

    # Only the issue's own project's eval rows (see ``_project_eval_rows``).
    rows = list(
        _project_eval_rows(cluster.project_id)
        .filter(member_q)
        .annotate(day=TruncDate("created_at"), score=EVAL_SCORE_EXPR)
        .filter(score__isnull=False)
        .values(
            "day",
            "custom_eval_config__name",
            "score",
            "trace_id",
            "trace_session_id",
        )
    )
    if not rows:
        return []

    # Group: {label: {day: [scores...], "prev": [...], "cur": [...]}}.
    # Score coercion (float vs bool) is done in SQL via EVAL_SCORE_EXPR so the
    # sparkline tracks pass-rate for sim/voice projects too.
    groups: dict = {}
    for r in rows:
        score = r["score"]
        label = r["custom_eval_config__name"] or "Unnamed eval"
        g = groups.setdefault(label, {"days": {}, "prev": [], "cur": [], "count": 0})
        g["days"].setdefault(r["day"], []).append(score)
        tid = str(r["trace_id"]) if r["trace_id"] else None
        sid = str(r["trace_session_id"]) if r["trace_session_id"] else None
        if (tid is not None and tid in cur_trace_set) or (
            sid is not None and sid in cur_session_set
        ):
            g["cur"].append(score)
        if (tid is not None and tid in prev_trace_set) or (
            sid is not None and sid in prev_session_set
        ):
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
        cur_avg = round(statistics.fmean(g["cur"]), 4) if g["cur"] else None
        prev_avg = round(statistics.fmean(g["prev"]), 4) if g["prev"] else None
        result.append(
            ScoreTrend(
                label=label,
                current=cur_avg,
                prev=prev_avg,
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
        # The active zone's weekday and hour, as TruncDate buckets the series.
        ts = timezone.localtime(ts)
        # Python: Monday=0..Sunday=6 → remap to Sun=0..Sat=6
        day = (ts.weekday() + 1) % 7
        hour = ts.hour
        counts[(day, hour)] = counts.get((day, hour), 0) + 1

    return [
        [HeatmapCell(day=d, hour=h, value=counts.get((d, h), 0)) for h in range(24)]
        for d in range(7)
    ]


def get_trends_tab(
    cluster_id: str,
    project_ids: list[str] | None = None,
    days: int = 14,
    tz: ZoneInfo | None = None,
) -> TrendsTabResponse | None:
    """Full Trends tab payload, day and hour buckets cut in ``tz`` (UTC)."""
    cluster = _cluster_qs_for_access(cluster_id, project_ids).first()
    if not cluster:
        return None
    project_id = str(cluster.project_id)
    zone = tz or ZoneInfo("UTC")

    with timezone.override(zone):
        return TrendsTabResponse(
            time_zone=zone.key,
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
    # Only the issue's own project's eval rows count.
    score_q = _cluster_eval_score_q(cluster)
    rows_q = eval_issue_rows_q(cluster)
    project_id = cluster.project_id
    if selected_trace_id:
        eval_score = _avg_eval_score(
            [selected_trace_id], score_q, project_id=project_id
        )
        if eval_score is None and selected_session_id:
            eval_score = _avg_session_eval_score(
                [selected_session_id], project_id=project_id, rows_q=rows_q
            )
    else:
        eval_score = _issue_avg_eval_score(
            trace_ids,
            session_ids or [],
            project_id=project_id,
            score_q=score_q,
            rows_q=rows_q,
        )
    if eval_score is not None:
        eval_score = round(eval_score, 4)

    return SidebarAIMetadata(
        model=model,
        model_version=model_version,
        project=project,
        eval_score=eval_score,
        trace_id=focus_trace_id,
    )


def _fetch_sidebar_evaluations(
    trace_ids: list[str],
    selected_trace_id: str | None = None,
    session_ids: list[str] | None = None,
    selected_session_id: str | None = None,
    *,
    project_id: str | None,
    organization: Any = None,
    memo: dict[Any, Any] | None = None,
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

    Only ``project_id``'s eval rows are grouped (see ``_project_eval_rows``),
    so an eval from another organization on the same trace id never shows.
    """
    if selected_trace_id:
        effective_trace_ids = [selected_trace_id]
        effective_session_ids = [selected_session_id] if selected_session_id else []
    else:
        effective_trace_ids = trace_ids
        effective_session_ids = session_ids or []
    if not effective_trace_ids and not effective_session_ids:
        return []

    member_q = Q(trace_id__in=effective_trace_ids)
    if effective_session_ids:
        member_q |= Q(trace_session_id__in=effective_session_ids)

    rows = list(
        _project_eval_rows(project_id)
        .filter(member_q)
        .values(
            "custom_eval_config__name",
            "output_bool",
            "output_float",
            "output_str",
            "trace_id",
            "trace_session_id",
        )
    )
    if not rows:
        return []

    groups: dict = {}
    for r in rows:
        label = r["custom_eval_config__name"] or "Unnamed eval"
        g = groups.setdefault(
            label,
            {"bools": [], "floats": [], "str_rows": []},
        )
        if r["output_bool"] is not None:
            g["bools"].append(r["output_bool"])
        if r["output_float"] is not None:
            g["floats"].append(r["output_float"])
        if r["output_str"]:
            g["str_rows"].append(
                (
                    str(r["output_str"]),
                    str(r["trace_id"]) if r["trace_id"] else None,
                    str(r["trace_session_id"]) if r["trace_session_id"] else None,
                )
            )

    # Gate emitted output_str values under the trace-wide recording rules:
    # if any trace behind a label's output_str is withheld (or missing from
    # the store, or organization is None), serve that label's text strict.
    emitted_str_rows = [
        item for g in groups.values() if not g["floats"] for item in g["str_rows"]
    ]
    withheld: frozenset[tuple[str, str]] = frozenset()
    session_traces: dict[str, list[str]] = {}
    if emitted_str_rows and organization is not None and project_id:
        needed_sessions = sorted(
            {sid for _, tid, sid in emitted_str_rows if tid is None and sid is not None}
        )
        if needed_sessions:
            try:
                session_traces = _session_traces_map(needed_sessions, project_id)
            except Exception as exc:  # noqa: BLE001 - fail closed on CH outage
                raise TraceEvidenceUnavailable(
                    "session trace lookup unavailable"
                ) from exc
        all_keys: list[tuple[str, str]] = []
        for _, tid, sid in emitted_str_rows:
            if tid is not None:
                all_keys.append(trace_evidence_key(project_id, tid))
            elif sid is not None:
                member_tids = list(session_traces.get(sid, ()))
                if (
                    selected_trace_id
                    and sid == selected_session_id
                    and selected_trace_id not in member_tids
                ):
                    member_tids.append(selected_trace_id)
                for member_tid in member_tids:
                    all_keys.append(trace_evidence_key(project_id, member_tid))
        withheld = withheld_trace_keys(organization, all_keys, memo=memo)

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
            # A label-only eval (output_str) carries no pass/fail verdict.
            result_str = "unscored"

        score: float | None = (
            round(statistics.fmean(g["floats"]), 4) if has_floats else None
        )
        value: str | None = None
        if not has_floats and g["str_rows"]:
            label_strict = organization is None or not project_id
            if not label_strict and project_id:
                for _, tid, sid in g["str_rows"]:
                    if tid is not None:
                        if trace_evidence_key(project_id, tid) in withheld:
                            label_strict = True
                            break
                    elif sid is not None:
                        member_tids = list(session_traces.get(sid, ()))
                        if (
                            selected_trace_id
                            and sid == selected_session_id
                            and selected_trace_id not in member_tids
                        ):
                            member_tids.append(selected_trace_id)
                        if not member_tids or any(
                            trace_evidence_key(project_id, mtid) in withheld
                            for mtid in member_tids
                        ):
                            label_strict = True
                            break
                    else:
                        label_strict = True
                        break
            strs = [
                (strict_text(raw) or "") if label_strict else raw
                for raw, _, _ in g["str_rows"]
            ]
            value = Counter(strs).most_common(1)[0][0]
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
    *,
    organization: Any = None,
    memo: dict[Any, Any] | None = None,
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
    trace_ids, member_session_ids, rep_map = _issue_eval_members(cluster_id, project_id)
    session_by_trace = {tid: sid for sid, tid in rep_map.items()}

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
        selected_trace_id=selected_trace_id,
        session_ids=member_session_ids,
        selected_session_id=selected_session_id,
        project_id=project_id,
        organization=organization,
        memo=memo,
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


def _build_root_causes(
    details: list[TraceErrorDetail], *, strict: bool = False
) -> list[RootCause]:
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
            if strict:
                text = (strict_text(text) or "").strip()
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
    details: list[TraceErrorDetail],
    root_causes: list[RootCause],
    *,
    strict: bool = False,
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
            cause_text = str(raw).strip()
            if strict:
                cause_text = (strict_text(cause_text) or "").strip()
            linked_rank = by_text.get(cause_text.lower())
            if linked_rank:
                break

        title = _recommendation_title_from_category(d.category)
        description = (d.recommendation or "").strip() or (d.description or "")
        immediate_fix = (d.immediate_fix or "").strip() or None
        insights = (d.llm_analysis or "").strip() or None
        evidence = [str(s) for s in (d.evidence_snippets or []) if s]
        if strict:
            title = (strict_text(title) or "").strip() or "Recommendation"
            description = (strict_text(description) or "").strip()
            if immediate_fix is not None:
                immediate_fix = (strict_text(immediate_fix) or "").strip() or None
            if insights is not None:
                insights = (strict_text(insights) or "").strip() or None
            evidence = [
                cleaned
                for snippet in evidence
                if (cleaned := (strict_text(snippet) or "").strip())
            ]

        result.append(
            Recommendation(
                id=d.error_id,
                title=title,
                description=description,
                priority=_urgency_to_priority(d.urgency_to_fix),
                root_cause_link=linked_rank,
                immediate_fix=immediate_fix,
                # ``llm_analysis`` is the agent's reasoning blob — useful as
                # "insights" context under the expandable card.
                insights=insights,
                evidence=evidence,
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
    cluster_id: str,
    trace_id: str,
    project_ids: list[str] | None = None,
    *,
    organization: Any = None,
    memo: dict[Any, Any] | None = None,
) -> DeepAnalysisResponse | None:
    """Read the cached deep analysis for ``trace_id`` within ``cluster_id``.

    Returns ``None`` when the cluster doesn't exist or the trace isn't
    part of it. Otherwise always returns a response — the ``status``
    field tells the frontend whether data is available.
    """
    project_id = _cluster_trace_project_id(cluster_id, trace_id, project_ids)
    if project_id is None:
        return None

    analysis = (
        TraceErrorAnalysis.objects.filter(trace_id=trace_id, project_id=project_id)
        .order_by("-analysis_date")
        .first()
    )
    status = deep_analysis_state.status(
        str(trace_id), project_id=project_id, has_analysis=bool(analysis)
    )

    if not analysis or status != "done":
        return DeepAnalysisResponse(
            status=status,
            trace_id=str(trace_id),
        )

    details = list(
        TraceErrorDetail.objects.filter(analysis=analysis).order_by("error_id")
    )
    strict = (
        traces_require_strict(organization, [(project_id, str(trace_id))], memo=memo)
        if details
        else False
    )
    root_causes = _build_root_causes(details, strict=strict)
    recommendations = _build_recommendations(details, root_causes, strict=strict)

    # Show the first IMMEDIATE-urgency immediate_fix as the headline fix —
    # if none, fall back to the first non-empty immediate_fix we find.
    immediate_fix: str | None = None
    for d in details:
        if (d.urgency_to_fix or "").upper() == "IMMEDIATE" and d.immediate_fix:
            candidate = d.immediate_fix.strip()
            if strict:
                candidate = (strict_text(candidate) or "").strip()
            if candidate:
                immediate_fix = candidate
                break
    if immediate_fix is None:
        for d in details:
            if d.immediate_fix:
                candidate = d.immediate_fix.strip()
                if strict:
                    candidate = (strict_text(candidate) or "").strip()
                if candidate:
                    immediate_fix = candidate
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
    - If the trace is already running, return ``running`` without
      re-dispatching (idempotent double-click protection).
    - Otherwise: claim the running marker and dispatch the Temporal
      activity. The view returns 202 ``running``.
    """
    # Import here to avoid pulling the Temporal runtime into module-load
    # time for everything that imports `feed.py`. Task modules can have
    # slow transitive imports (agentic_eval, CH vector clients, etc).
    from tracer.tasks import run_deep_analysis_on_demand

    project_id = _cluster_trace_project_id(cluster_id, trace_id, project_ids)
    if project_id is None:
        return None

    has_analysis = TraceErrorAnalysis.objects.filter(
        trace_id=trace_id, project_id=project_id
    ).exists()

    # Idempotent click: cached result exists and user didn't ask for a
    # re-run → no-op, frontend reads existing results from GET.
    if has_analysis and not force:
        return DeepAnalysisDispatchResponse(status="done", trace_id=str(trace_id))

    # Atomic claim (cache.add): a second click while a run is in flight gets
    # False and returns ``running`` without re-dispatching. ``force`` re-runs
    # even mid-flight (the marker is already set, so the guard is skipped).
    claimed = deep_analysis_state.set_running(str(trace_id), project_id=project_id)
    if not claimed and not force:
        return DeepAnalysisDispatchResponse(status="running", trace_id=str(trace_id))

    # The worker reads, bills and stores the analysis in the cluster's
    # project: the same trace id can exist in another project or organization.
    run_deep_analysis_on_demand.delay(str(trace_id), bool(force), project_id=project_id)

    return DeepAnalysisDispatchResponse(status="running", trace_id=str(trace_id))

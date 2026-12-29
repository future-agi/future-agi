"""
Service layer for the Error Feed API.

Orchestrates queries and applies business rules.
Views call services here — never queries directly.
Returns typed dataclasses from tracer.types.feed_types.
"""

from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog

from tracer.queries import feed as feed_queries
from tracer.types.feed_types import (
    DeepAnalysisDispatchResponse,
    DeepAnalysisResponse,
    FeedDetailCore,
    FeedListResponse,
    FeedSidebar,
    FeedStats,
    FeedUpdatePayload,
    OverviewResponse,
    TracesTabResponse,
    TrendsTabResponse,
)

if TYPE_CHECKING:
    from tfc.logging.feed_stages import FeedStages

logger = structlog.get_logger(__name__)


def list_feed_issues(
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
    """Paginated Error Feed list across the given projects."""
    if stages is not None:
        stages.move("pg_select")
    try:
        return feed_queries.list_clusters(
            project_ids,
            stages=stages,
            search=search,
            status=status,
            severity=severity,
            fix_layer=fix_layer,
            source=source,
            issue_group=issue_group,
            time_range_days=time_range_days,
            sort_by=sort_by,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
        )
    finally:
        if stages is not None:
            stages.move()


def get_feed_stats(
    project_ids: list[str], *, time_range_days: int | None = None
) -> FeedStats:
    """Top stats bar totals for the list view."""
    return feed_queries.get_stats(project_ids, time_range_days=time_range_days)


def get_feed_detail(
    cluster_id: str, project_ids: list[str] | None = None, *, organization: Any = None
) -> FeedDetailCore | None:
    """Detail core (list row fields + success/representative trace previews).

    The previews are served under the recording gate of their traces in
    ``organization``; where it is ``None``, with no URL at all. The RCA is
    always served in strict mode, with no URL at all.
    """
    return feed_queries.get_cluster_detail(cluster_id, project_ids, organization)


def get_rca_trace(
    cluster_id: str, project_ids: list[str] | None = None
) -> list[dict] | None:
    """Lazy read of the persisted RCA investigation trail for a cluster."""
    return feed_queries.get_cluster_rca_trace(cluster_id, project_ids)


def update_feed_issue(
    cluster_id: str,
    project_ids: list[str] | None,
    payload: FeedUpdatePayload,
    *,
    organization: Any = None,
) -> FeedDetailCore | None:
    """Update status/severity/assignee on a cluster. Returns fresh detail,
    read as ``get_feed_detail`` reads it in ``organization``; where the
    recording gate of its traces reaches no verdict, with every preview and
    the RCA in strict mode, as the update is already saved."""
    detail = feed_queries.update_cluster(cluster_id, project_ids, payload, organization)
    if detail is not None:
        logger.info(
            "feed_issue_updated",
            cluster_id=cluster_id,
            status=payload.status,
            severity=payload.severity,
        )
    return detail


def get_overview_tab(
    cluster_id: str,
    project_ids: list[str] | None = None,
    *,
    rep_limit: int = 20,
    organization: Any = None,
) -> OverviewResponse | None:
    """Overview tab: events over time, pattern summary, representative traces.

    What it serves of a trace is served under the recording gate of its
    traces in ``organization``; where it is ``None``, with no URL at all.
    """
    return feed_queries.get_overview(
        cluster_id, project_ids, rep_limit=rep_limit, organization=organization
    )


def get_traces_tab(
    cluster_id: str,
    project_ids: list[str] | None = None,
    *,
    limit: int = 50,
    offset: int = 0,
    organization: Any = None,
    search: str = "",
) -> TracesTabResponse | None:
    """Traces tab: aggregates + paginated trace list, narrowed by ``search``
    (blank: every linked trace).

    Each row's input is served under the recording gate of its trace in
    ``organization``; where it is ``None``, with no URL at all.
    """
    return feed_queries.get_traces_tab(
        cluster_id,
        project_ids,
        limit=limit,
        offset=offset,
        organization=organization,
        search=search,
    )


def get_trends_tab(
    cluster_id: str,
    project_ids: list[str] | None = None,
    *,
    days: int = 14,
    tz: ZoneInfo | None = None,
) -> TrendsTabResponse | None:
    """Trends tab: KPI metrics, daily events, score trends, heatmap."""
    return feed_queries.get_trends_tab(cluster_id, project_ids, days=days, tz=tz)


def get_sidebar(
    cluster_id: str,
    project_ids: list[str] | None = None,
    *,
    trace_id: str | None = None,
    organization: Any = None,
    memo: dict[Any, Any] | None = None,
) -> FeedSidebar | None:
    """Right panel: timeline, AI metadata, evaluations, co-occurring issues.

    ``trace_id`` scopes AI Metadata + Evaluations to that specific trace
    so the sidebar stays in sync with the Overview tab's selection.
    """
    return feed_queries.get_sidebar(
        cluster_id,
        project_ids,
        trace_id=trace_id,
        organization=organization,
        memo=memo,
    )


def get_deep_analysis(
    cluster_id: str,
    project_ids: list[str] | None = None,
    *,
    trace_id: str,
    organization: Any = None,
    memo: dict[Any, Any] | None = None,
) -> DeepAnalysisResponse | None:
    """Read the cached deep analysis for a cluster's trace."""
    return feed_queries.get_deep_analysis(
        cluster_id,
        trace_id,
        project_ids,
        organization=organization,
        memo=memo,
    )


def dispatch_deep_analysis(
    cluster_id: str,
    project_ids: list[str] | None = None,
    *,
    trace_id: str,
    force: bool = False,
) -> DeepAnalysisDispatchResponse | None:
    """Kick off (or no-op) a deep analysis run on the given trace."""
    logger.info(
        "deep_analysis_dispatch",
        cluster_id=cluster_id,
        trace_id=trace_id,
        force=force,
    )
    return feed_queries.dispatch_deep_analysis(
        cluster_id, trace_id, project_ids, force=force
    )


def post_rca_comment_to_linked_issue(cluster_pk: str) -> bool:
    """Post the cluster's cached RCA as a comment on its linked Linear issue.

    Called after an RCA run persists its synthesis: a ticket filed before the
    analysis ran would otherwise stay bare forever (Linear issues are
    user-owned after creation, so we comment rather than rewrite the
    description). The comment goes through the Linear connection of the
    workspace that owns the cluster's project, the same one issue creation
    uses, whatever workspace this thread has bound. Best-effort — returns
    False when there's no linked issue, the project has no workspace in its
    organization, that workspace has no connection, or the API call fails;
    never raises.
    """
    # Lazy imports: views.feed imports this module, so a module-level import
    # of linear_issue_view would be circular; integrations stays off the
    # feed-query hot path.
    from integrations.services.credentials import CredentialManager
    from integrations.services.linear_service import LinearService
    from tfc.middleware.workspace_context import restored_workspace_context
    from tracer.models.trace_error_analysis import TraceErrorGroup
    from tracer.services.feed_recording_gate import strict_text
    from tracer.views.feed.linear_issue_view import (
        _cluster_url,
        _linear_connection_in_scope,
    )

    cluster_id: str | None = None
    issue_id: str | None = None
    try:
        cluster = (
            TraceErrorGroup.objects.filter(id=cluster_pk)
            .select_related("project", "project__workspace", "project__organization")
            .first()
        )
        if (
            cluster is None
            or not cluster.external_issue_id
            or not cluster.rca_synthesis
        ):
            return False
        cluster_id = cluster.cluster_id
        issue_id = cluster.external_issue_id

        project = cluster.project
        workspace = project.workspace
        organization_id = str(project.organization_id)
        if workspace is None or str(workspace.organization_id) != organization_id:
            return False
        # Bind the cluster's own workspace for the lookup so a context left on
        # this thread cannot widen or move the scope.
        with restored_workspace_context(
            workspace=workspace, organization=project.organization
        ):
            connection = _linear_connection_in_scope(project.organization, workspace)
        if connection is None:
            return False

        synthesis = (strict_text(cluster.rca_synthesis) or "").strip()
        fix = (strict_text(cluster.rca_fix) or "").strip() if cluster.rca_fix else None
        if not synthesis and not fix:
            return False

        parts = [f"**RCA completed** (confidence: {cluster.rca_confidence or '—'})"]
        url = _cluster_url(cluster.cluster_id)
        if url:
            parts[0] += f" — [view cluster]({url})"
        if synthesis:
            parts.append(synthesis)
        if fix:
            parts.append(f"**Recommended fix**\n\n{fix}")

        credentials = CredentialManager.decrypt(connection.encrypted_credentials)
        LinearService().create_comment(
            credentials, cluster.external_issue_id, "\n\n".join(parts)
        )
    except Exception:  # noqa: BLE001
        logger.exception(
            "linear_rca_comment_failed",
            cluster_pk=cluster_pk,
            cluster_id=cluster_id,
            issue_id=issue_id,
        )
        return False

    logger.info(
        "linear_rca_comment_posted",
        cluster_id=cluster.cluster_id,
        issue_id=cluster.external_issue_id,
    )
    return True

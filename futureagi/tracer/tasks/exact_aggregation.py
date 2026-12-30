"""Background refresh workers for exact aggregate snapshots.

Only normalized query identities cross the task boundary. Authentication and
tenant ownership are checked by the HTTP endpoint before enqueue; workers
re-resolve tenant records and publish only a fully complete exact payload.
"""

from __future__ import annotations

from inspect import unwrap
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any, cast

import structlog

from tfc.temporal import temporal_activity
from tracer.constants.dashboard import eval_snapshot_semantics
from tracer.services.exact_aggregation_cache import (
    EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS,
    EXACT_AGGREGATION_SCHEDULE_TO_START_TIMEOUT_SECONDS,
    EXACT_AGGREGATION_WORKFLOW_EXECUTION_TIMEOUT_SECONDS,
    EXACT_AGGREGATION_WORKFLOW_RUN_TIMEOUT_SECONDS,
    GROUPED_FILTER_DASHBOARD_NAMESPACE,
    ORDERED_DASHBOARD_NAMESPACE,
    SOURCE_SCOPED_DASHBOARD_NAMESPACE,
    ExactRefreshBusy,
    activate_exact_refresh,
    exact_payload_is_complete,
    finish_exact_refresh,
    publish_exact_snapshot_for_refresh,
    record_exact_refresh_busy,
    refresh_claim_is_current,
    start_exact_refresh,
)

logger = structlog.get_logger(__name__)

EXACT_AGGREGATION_TASK_QUEUE = "exact_aggregation"
EXACT_AGGREGATION_LEASE_RENEW_INTERVAL_SECONDS = 60
# Every namespace that publishes a dashboard query result.
DASHBOARD_QUERY_NAMESPACES = (
    "dashboard-query",
    GROUPED_FILTER_DASHBOARD_NAMESPACE,
    SOURCE_SCOPED_DASHBOARD_NAMESPACE,
    ORDERED_DASHBOARD_NAMESPACE,
)


def _reauthorize_exact_observe_project(identity: dict[str, Any]) -> None:
    """Re-resolve the trusted tenant scope before any Observe read."""

    from accounts.models import Organization, Workspace
    from tracer.utils.workspace_scope import project_queryset_for_stored_workspace

    organization_id = identity.get("organization_id")
    project_id = identity.get("project_id")
    if not organization_id or not project_id:
        raise ValueError("exact Observe tenant scope is unavailable")
    workspace_id = identity.get("workspace_id")
    if not workspace_id:
        # An Observe refresh reads one workspace; reads without one are served
        # directly and schedule none.
        raise ValueError("Observe refresh needs a workspace")

    organization = Organization.objects.get(id=organization_id)
    workspace = Workspace.no_workspace_objects.get(
        id=workspace_id,
        organization=organization,
        is_active=True,
    )
    if (
        not project_queryset_for_stored_workspace(workspace)
        .filter(id=project_id)
        .exists()
    ):
        raise ValueError("exact Observe project scope is unavailable")


def _renew_exact_refresh_lease_until_stopped(
    *,
    namespace: str,
    identity: dict[str, Any],
    refresh_token: str,
    stop_event: Event,
) -> None:
    """Keep ownership alive while a synchronous exact read is still executing.

    Temporal cancellation cannot interrupt the thread that executes a synchronous
    database call.  Renewal therefore lives beside that sync call and
    continues until the function actually returns, preventing a replacement
    claim from overlapping the still-running database work.  Every renewal is
    token-fenced; a stale activity can neither revive nor overwrite a newer
    owner's lease.
    """

    while not stop_event.wait(EXACT_AGGREGATION_LEASE_RENEW_INTERVAL_SECONDS):
        activate_exact_refresh(namespace, identity, refresh_token)


def _chart_payload(namespace: str, identity: dict[str, Any]) -> Any:
    """The project charts, on this worker's own wall."""
    from django.conf import settings

    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.services.read_deadlines import ReadDeadline
    from tracer.utils.graphs_optimized import (
        read_eval_charts,
        read_system_metric_charts,
    )

    project_id = str(identity["project_id"])
    common: dict[str, Any] = {
        "project_id": project_id,
        "filters": list(identity.get("filters") or []),
        "interval": str(identity["interval"]),
        "deadline": ReadDeadline.start(int(settings.GRAPH_BACKGROUND_WALL_MS)),
    }
    if namespace == "observe-all-system-graphs":
        return read_system_metric_charts(**common)
    config_id = (identity.get("req_data_config") or {}).get("id")
    eval_config = CustomEvalConfig.objects.select_related("eval_template").get(
        id=config_id, project_id=project_id, deleted=False
    )
    return read_eval_charts(**common, eval_config=eval_config)


def _observe_payload(namespace: str, identity: dict[str, Any]) -> Any:
    from django.conf import settings

    from tracer.services.trajectdb.exact_graph_reads import (
        read_exact_agent_graph,
        read_exact_annotation_graph,
        read_exact_eval_graph,
        read_exact_session_system_graph,
        read_exact_system_graph,
        read_exact_user_system_graph,
    )
    from tracer.services.trajectdb.query_service import TrajectDbQueryService

    _reauthorize_exact_observe_project(identity)
    if namespace in {"observe-all-system-graphs", "observe-eval-chart-series"}:
        return _chart_payload(namespace, identity)
    scope: dict[str, Any] = {
        "analytics": TrajectDbQueryService(),
        "project_id": str(identity["project_id"]),
        "filters": list(identity.get("filters") or []),
        # A read that names no limit gets the interactive one, 5 seconds.
        "timeout_ms": int(settings.GRAPH_BACKGROUND_WALL_MS),
    }
    if namespace == "observe-agent-graph":
        return read_exact_agent_graph(
            **scope,
            observe_type=str(identity.get("observe_type") or "trace"),
        )
    common = {**scope, "interval": str(identity["interval"])}
    if namespace == "observe-system-graph":
        return read_exact_system_graph(
            **common,
            metric_id=str(identity.get("metric_id") or ""),
            observe_type=str(identity.get("observe_type") or "trace"),
        )
    if namespace == "observe-user-system-graph":
        return read_exact_user_system_graph(
            **common,
            metric_id=str(identity.get("metric_id") or "active_users"),
        )
    if namespace == "observe-session-system-graph":
        return read_exact_session_system_graph(
            **common,
            metric_id=str(identity.get("metric_id") or "session_count"),
        )
    if namespace == "observe-eval-graph":
        return read_exact_eval_graph(
            **common,
            req_data_config=dict(identity.get("req_data_config") or {}),
            observe_type=str(identity.get("observe_type") or "trace"),
            aggregation_context=str(identity.get("aggregation_context") or "trace"),
        )
    if namespace == "observe-annotation-graph":
        return read_exact_annotation_graph(
            **common,
            req_data_config=dict(identity.get("req_data_config") or {}),
            observe_type=str(identity.get("observe_type") or "trace"),
            aggregation_context=str(identity.get("aggregation_context") or "trace"),
        )
    raise ValueError("unsupported exact Observe refresh namespace")


def _dashboard_payload(identity: dict[str, Any]) -> Any:
    from accounts.models import Workspace
    from tracer.views.dashboard import DashboardWidgetViewSet

    lookup: dict[str, Any] = {
        "id": identity["workspace_id"],
        "is_active": True,
    }
    if "organization_id" in identity:
        lookup["organization_id"] = identity["organization_id"]
    workspace = Workspace.no_workspace_objects.select_related("organization").get(
        **lookup
    )
    response = DashboardWidgetViewSet()._execute_ch_query_config(
        dict(identity.get("query_config") or {}),
        workspace,
        refresh=True,
        _exact_worker=True,
        cache_identity_override=identity,
    )
    payload = getattr(response, "data", {}).get("result")
    if not exact_payload_is_complete(payload):
        raise RuntimeError("dashboard exact refresh did not complete")
    semantics = identity.get("eval_snapshot_semantics")
    if semantics is not None:
        return {**cast(dict[str, Any], payload), "eval_snapshot_semantics": semantics}
    return payload


def _eval_usage_payload(identity: dict[str, Any]) -> Any:
    from accounts.models import Organization, Workspace
    from model_hub.serializers.contracts import EvalUsageQuerySerializer
    from model_hub.views.separate_evals import EvalUsageStatsView

    organization = Organization.objects.get(id=identity["organization_id"])
    workspace_id = identity.get("workspace_id")
    if not workspace_id:
        # A Usage refresh reads one workspace; reads without one are served
        # directly and schedule none.
        raise ValueError("Eval Usage refresh needs a workspace")
    workspace = Workspace.objects.get(
        id=workspace_id,
        organization=organization,
        is_active=True,
    )
    query_serializer = EvalUsageQuerySerializer(
        data={
            "page": identity["page"],
            "page_size": identity["page_size"],
            "period": identity["period"],
            "start_date": identity.get("start_date"),
            "end_date": identity.get("end_date"),
            "refresh": True,
        }
    )
    query_serializer.is_valid(raise_exception=True)
    request = SimpleNamespace(
        validated_query_data=query_serializer.validated_data,
        organization=organization,
        workspace=workspace,
        user=SimpleNamespace(organization=organization),
        _exact_aggregation_worker=True,
    )
    if "source_scope" in identity:
        # The view computes nothing for a project scope other than this one.
        request._exact_source_scope = identity["source_scope"]
    # Bypass only the HTTP serializer decorator. The original method still
    # performs template ownership checks and wire-format serialization.
    response = unwrap(EvalUsageStatsView.get)(
        EvalUsageStatsView(),
        request,
        identity["template_id"],
    )
    payload = getattr(response, "data", {}).get("result")
    if not exact_payload_is_complete(payload):
        raise RuntimeError("Eval Usage exact refresh did not complete")
    return payload


def _attribute_detail_payload(identity: dict[str, Any]) -> Any:
    """Re-authorize then compute one exact span-attribute snapshot."""

    from accounts.models import Workspace
    from tracer.services.trajectdb.exact_attribute_detail import (
        read_exact_attribute_detail,
    )
    from tracer.utils.workspace_scope import project_queryset_for_stored_workspace

    workspace = Workspace.objects.select_related("organization").get(
        id=identity["workspace_id"],
        organization_id=identity["organization_id"],
        is_active=True,
    )
    organization = workspace.organization
    if (
        not project_queryset_for_stored_workspace(workspace)
        .filter(id=identity["project_id"])
        .exists()
    ):
        raise ValueError("attribute detail project scope is unavailable")
    return read_exact_attribute_detail(
        project_id=str(identity["project_id"]),
        attribute_key=str(identity["attribute_key"]),
        horizon_days=int(identity.get("horizon_days") or 365),
        organization=organization,
    )


def _load_exact_payload(namespace: str, identity: dict[str, Any]) -> Any:
    if namespace.startswith("observe-"):
        from tracer.services.read_deadlines.graph_metric_statistic import (
            stamp_snapshot_statistic,
        )

        # The payload names its statistic, so a reader can label the series.
        return stamp_snapshot_statistic(
            namespace,
            identity.get("metric_id"),
            _observe_payload(namespace, identity),
        )
    if namespace in DASHBOARD_QUERY_NAMESPACES:
        return _dashboard_payload(identity)
    if namespace == "eval-usage":
        return _eval_usage_payload(identity)
    if namespace == "attribute-detail":
        return _attribute_detail_payload(identity)
    raise ValueError("unsupported exact aggregation refresh namespace")


@temporal_activity(
    name="tracer.refresh_exact_aggregation_snapshot",
    time_limit=EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS,
    queue=EXACT_AGGREGATION_TASK_QUEUE,
    schedule_to_start_timeout=EXACT_AGGREGATION_SCHEDULE_TO_START_TIMEOUT_SECONDS,
    workflow_run_timeout=EXACT_AGGREGATION_WORKFLOW_RUN_TIMEOUT_SECONDS,
    workflow_execution_timeout=EXACT_AGGREGATION_WORKFLOW_EXECUTION_TIMEOUT_SECONDS,
    # Exact reads can be expensive. Do not multiply database load after a
    # timeout; the cache state exposes a sanitized failure and an explicit
    # user refresh creates a new, deduplicated workflow. The activity remains
    # idempotent under Temporal's at-least-once delivery semantics.
    max_retries=0,
)
def refresh_exact_aggregation_snapshot(
    *,
    namespace: str,
    identity: dict[str, Any],
    refresh_token: str,
) -> None:
    """Compute then atomically publish one exact snapshot.

    ``ExactRefreshBusy`` (another read holds this read's single-flight slot)
    publishes nothing and records no failed state: the claim is released as
    a deferred admission is (``read_or_schedule_exact_snapshot``), so a cold
    chart stays pending, a cached one stays served, and the next poll
    schedules the refresh again.
    """

    succeeded = False
    busy = False
    deferred = False
    renewal_stop: Event | None = None
    renewal_thread: Thread | None = None
    renewal_started = False
    try:
        # A workflow accepted by an old/misconfigured worker can fail before
        # this function is called.  Claims therefore begin as dispatch
        # leases and are promoted here, before the database is touched.  A late
        # delivery after lease expiry is fenced out by a newer poll's token.
        outcome = start_exact_refresh(namespace, identity, refresh_token)
        deferred = outcome == "deferred"
        if outcome != "started":
            return
        if namespace in DASHBOARD_QUERY_NAMESPACES:
            supported = eval_snapshot_semantics(identity.get("query_config") or {})
            if identity.get("eval_snapshot_semantics") != supported:
                # The publication key belongs to the enqueuing reader.
                return
        renewal_stop = Event()
        renewal_thread = Thread(
            target=_renew_exact_refresh_lease_until_stopped,
            kwargs={
                "namespace": namespace,
                "identity": identity,
                "refresh_token": refresh_token,
                "stop_event": renewal_stop,
            },
            name="exact-aggregation-lease-renewal",
            daemon=True,
        )
        renewal_thread.start()
        renewal_started = True
        payload = _load_exact_payload(namespace, identity)
        if not refresh_claim_is_current(
            namespace,
            identity,
            refresh_token,
        ):
            return
        published = publish_exact_snapshot_for_refresh(
            namespace,
            identity,
            payload,
            refresh_token,
        )
        succeeded = published is not None
    except ExactRefreshBusy:
        busy = True
        delay = record_exact_refresh_busy(namespace, identity)
        logger.info(
            "exact_aggregation_background_refresh_busy",
            namespace=namespace,
            retry_after_seconds=delay,
        )
    except Exception as exc:
        # Never log identity values, SQL, or database diagnostics at this
        # boundary. The refresh state is intentionally only running/failed.
        logger.warning(
            "exact_aggregation_background_refresh_failed",
            namespace=namespace,
            error_type=type(exc).__name__,
        )
        # Mark the Temporal workflow failed without copying database/tenant
        # diagnostics into the workflow error or activity wrapper logs.
        raise RuntimeError("exact aggregation refresh failed") from None
    finally:
        if renewal_stop is not None:
            renewal_stop.set()
        if renewal_thread is not None and renewal_started:
            try:
                renewal_thread.join(timeout=1)
            except RuntimeError as exc:
                # Finishing the fenced claim is more important than a local
                # thread bookkeeping error. A late renewal still cannot revive
                # a lock once the token-fenced finish removes it.
                logger.warning(
                    "exact_aggregation_lease_renewal_join_failed",
                    namespace=namespace,
                    error_type=type(exc).__name__,
                )
        # A busy read is released like a deferred admission: no failed state,
        # nothing published, so the next poll can schedule it again.
        finish_exact_refresh(
            namespace,
            identity,
            refresh_token,
            succeeded=succeeded or busy or deferred,
        )


__all__ = [
    "EXACT_AGGREGATION_TASK_QUEUE",
    "refresh_exact_aggregation_snapshot",
]

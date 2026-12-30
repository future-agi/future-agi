"""The charts of a project: its system metrics and its evals over time.

Both come from ``ObserveChartReader``, with the filters of the project's lists,
inside one interactive wall. A read that fails raises; nothing partial stands in
for it. An eval chart that takes longer than the wall is finished by the
background worker.
"""

from typing import Any

import structlog
from django.conf import settings

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.services.exact_aggregation_cache import (
    exact_payload_is_complete,
    read_or_schedule_exact_snapshot,
)
from tracer.services.read_deadlines.graph_metric_statistic import with_metric_statistic
from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.errors import (
    is_read_budget_error,
    is_read_unavailable_error,
)

logger = structlog.get_logger(__name__)

EVAL_CHART_NAMESPACE = "observe-eval-chart-series"
# Part of a snapshot's key. Versions up to 10 were computed from another store.
EVAL_CHART_PAYLOAD_VERSION = 11


class EvalGraphConfigurationError(ValueError):
    """The requested eval is missing or outside the authorized project."""


class EvalGraphReadError(RuntimeError):
    """The eval results could not be read."""


class SystemMetricGraphReadError(RuntimeError):
    """The system metrics could not be read."""


def _interactive_deadline() -> ReadDeadline:
    return ReadDeadline.start(settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS)


def _annotation_label_ids(project_id: str, filters: list[dict]) -> list[str] | None:
    """The labels a span or trace needs a score for to count as annotated. Only
    that filter asks for them."""
    named = {item.get("column_id") or item.get("columnId") for item in filters}
    if "has_annotation" not in named:
        return None
    from tracer.utils.helper import get_annotation_labels_for_project

    labels = get_annotation_labels_for_project(project_id)
    return [str(label_id) for label_id in labels.values_list("id", flat=True)]


def read_system_metric_charts(
    *,
    project_id: str,
    filters: list[dict],
    interval: str,
    deadline: ReadDeadline,
) -> dict[str, Any]:
    """Every system metric's series, by its name. The caller authorizes the
    project."""
    from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
        ObserveChartReader,
    )

    return ObserveChartReader(
        project_id,
        filters,
        interval,
        annotation_label_ids=_annotation_label_ids(project_id, filters),
        deadline=deadline,
    ).system_metrics()


def read_eval_charts(
    *,
    project_id: str,
    filters: list[dict],
    interval: str,
    eval_config: CustomEvalConfig,
    deadline: ReadDeadline,
) -> list[dict[str, Any]]:
    """The series of ``eval_config``, which must be the project's own: the
    results name no project."""
    from tracer.services.topics.observe_filter import with_topic_units
    from tracer.services.trajectdb.query_builders.dashboard_view_helpers import (
        ObserveChartReader,
    )

    template = eval_config.eval_template
    # The trace list opens on a topic as well; its chart reads all its units.
    filters = with_topic_units(project_id, list(filters or []))
    return ObserveChartReader(
        project_id,
        filters,
        interval,
        annotation_label_ids=_annotation_label_ids(project_id, filters),
        deadline=deadline,
    ).eval_series(
        str(eval_config.id),
        eval_config.name or "Unknown",
        (template.config or {}).get("output", "SCORE"),
        template.choices or [],
    )


def _read_or_finish_later(
    *,
    project_id: str,
    filters: list[dict],
    interval: str,
    req_data_config: dict,
    eval_config: CustomEvalConfig,
    refresh: bool,
    organization_id: str | None,
    workspace_id: str | None,
) -> list[dict[str, Any]]:
    """An eval chart read now or, when it takes longer than a request may, by the
    worker (``tasks.exact_aggregation``): the answer is ``pending`` until its
    snapshot is there. The worker reads for one workspace, so without one there
    is only the read now."""
    config_id, name = str(eval_config.id), eval_config.name or "Unknown"
    identity = {
        "project_id": project_id,
        "filters": filters,
        "interval": interval,
        "req_data_config": {**req_data_config, "id": config_id},
        "eval_name": name,
        "payload_version": EVAL_CHART_PAYLOAD_VERSION,
        "organization_id": str(organization_id or ""),
        "workspace_id": str(workspace_id or ""),
    }
    pending = {
        "id": config_id,
        "name": name,
        "metric_name": config_id,
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
        "query_refreshing": True,
    }

    def snapshot(**how: bool) -> list[dict[str, Any]]:
        return read_or_schedule_exact_snapshot(
            EVAL_CHART_NAMESPACE, identity, pending_payload=[pending], **how
        )

    can_wait = bool(organization_id and workspace_id)
    if can_wait:
        # Asked first, so that a poll never repeats the read it is waiting for.
        kept = snapshot(
            refresh=False, schedule_on_miss=False, follow_admission_queue=not refresh
        )
        if any(item.get("query_refreshing") is True for item in kept):
            return kept
        if exact_payload_is_complete(kept):
            return snapshot(refresh=True) if refresh else kept
        if not refresh and any(item.get("query_refresh_failed") for item in kept):
            return kept
    try:
        return read_eval_charts(
            project_id=project_id,
            filters=filters,
            interval=interval,
            eval_config=eval_config,
            deadline=_interactive_deadline(),
        )
    except Exception as exc:
        if not (can_wait and is_read_budget_error(exc)):
            raise
        return snapshot(refresh=True)


def get_eval_graph_data(
    interval: str,
    filters: list[dict],
    property: str,
    observe_type: str,
    req_data_config: dict,
    eval_logger_filters: dict,
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> Any:
    """The series of one eval of the project in ``eval_logger_filters``."""
    del property, observe_type

    custom_eval_config_id = req_data_config.get("id")
    project_id = eval_logger_filters.get("project_id")
    if not custom_eval_config_id or not project_id:
        raise EvalGraphConfigurationError(
            "Evaluation config is not available for this project"
        )

    # The results have no project, so the config must be proven to be this
    # project's before any of them is read.
    try:
        custom_eval_config = CustomEvalConfig.objects.select_related(
            "eval_template"
        ).get(id=custom_eval_config_id, deleted=False, project_id=project_id)
    except CustomEvalConfig.DoesNotExist:
        raise EvalGraphConfigurationError(
            "Evaluation config is not available for this project"
        ) from None

    try:
        return _read_or_finish_later(
            project_id=str(project_id),
            filters=list(filters or []),
            interval=interval,
            req_data_config=req_data_config,
            eval_config=custom_eval_config,
            refresh=refresh,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
    except Exception as exc:
        logger.exception(
            "eval_graph_read_failed",
            error_type=type(exc).__name__,
            eval_config_id=str(custom_eval_config_id),
        )
        raise EvalGraphReadError(
            "Evaluation graph data is temporarily unavailable"
        ) from None


def _read_direct_system_metrics(
    *,
    project_id: str,
    filters: list[dict],
    interval: str,
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """``read_system_metric_charts`` on the interactive wall."""
    from tracer.services.trajectdb.query_builders.trace_skills import (
        UnsupportedFilterShapeError,
    )

    del refresh, organization_id, workspace_id
    try:
        return read_system_metric_charts(
            project_id=project_id,
            filters=filters,
            interval=interval,
            deadline=_interactive_deadline(),
        )
    except Exception as exc:
        logger.exception(
            "system_metric_graph_read_failed",
            error_type=type(exc).__name__,
        )
        if is_read_unavailable_error(exc) or isinstance(
            exc, UnsupportedFilterShapeError
        ):
            raise SystemMetricGraphReadError(
                "System metric graph data is temporarily unavailable"
            ) from None
        raise


def get_all_system_metrics(
    interval: str,
    filters: list[dict],
    property: str,
    system_metric_filters: dict,
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict:
    """The latency, token, cost and traffic series of a project."""
    del property

    project_id = system_metric_filters.get("project_id")
    if not project_id:
        raise ValueError("project_id must be provided")

    metrics = _read_direct_system_metrics(
        project_id=str(project_id),
        filters=filters,
        interval=interval,
        refresh=refresh,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    # The public response has these four; the reader knows more metrics.
    return {
        **{
            key: metrics.get(key, [])
            for key in ("latency", "tokens", "cost", "traffic")
        },
        **{key: value for key, value in metrics.items() if key.startswith("query_")},
    }


def get_system_metric_data(
    interval: str,
    filters: list[dict],
    property: str,
    req_data_config: dict,
    system_metric_filters: dict,
    observe_type: str = "span",
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict:
    """The series of one system metric of a project."""
    del property

    metric_name = req_data_config.get("id")
    if not metric_name:
        raise ValueError("Metric name is required")

    if observe_type != "charts":
        raise ValueError("Only project-scoped chart metrics are supported")

    project_id = system_metric_filters.get("project_id")
    if not project_id:
        raise ValueError("project_id must be provided")

    metrics = _read_direct_system_metrics(
        project_id=str(project_id),
        filters=filters,
        interval=interval,
        refresh=refresh,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    metric_key = metric_name if metric_name in metrics else "latency"
    traffic_by_timestamp = {
        point.get("timestamp"): point.get("traffic", 0)
        for point in metrics.get("traffic", [])
    }
    payload = {
        "metric_name": metric_name,
        "data": [
            {
                "timestamp": point.get("timestamp"),
                "value": point.get("value", 0),
                "primary_traffic": traffic_by_timestamp.get(point.get("timestamp"), 0),
            }
            for point in metrics.get(metric_key, [])
        ],
        **{key: value for key, value in metrics.items() if key.startswith("query_")},
    }
    return with_metric_statistic(payload, "trace", metric_key)

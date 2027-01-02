import math
import traceback
from copy import copy
from datetime import datetime, timedelta
from uuid import UUID

import structlog
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    CharField,
    Count,
    Exists,
    ExpressionWrapper,
    FloatField,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    Value,
)
from django.db.models.functions import Cast, Extract, Floor, Lower
from django.http import Http404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers as drf_serializers
from rest_framework import status as drf_status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from agentcc.permissions import RefusesSupportWritesMixin
from common.utils.page_limits import clamp_page_size
from model_hub.utils.workspace_scope import request_organization
from tfc.utils.api_contracts import ExplicitQueryAutoSchema, validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.base_viewset import (
    BaseModelViewSetMixin,
    BaseModelViewSetMixinWithUserOrg,
    no_workspace_q,
)
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.monitor import (
    MONITOR_DELIVERY_CREDENTIAL_FIELDS,
    MonitorMetricTypeChoices,
    UserAlertMonitor,
    UserAlertMonitorLog,
    mask_delivery_credential,
)
from tracer.models.project import Project
from tracer.permissions.metrics import MonitorWritePermission
from tracer.serializers.monitor import (
    AgentAlertLogSerializer,
    UserAlertMonitorBulkMuteRequestSerializer,
    UserAlertMonitorBulkSelectionFilterSerializer,
    UserAlertMonitorCreateResponseSerializer,
    UserAlertMonitorDetailSerializer,
    UserAlertMonitorDuplicateResponseSerializer,
    UserAlertMonitorDuplicateSerializer,
    UserAlertMonitorEntitlementResponseSerializer,
    UserAlertMonitorGraphResponseSerializer,
    UserAlertMonitorListQuerySerializer,
    UserAlertMonitorListResponseSerializer,
    UserAlertMonitorLogResolveRequestSerializer,
    UserAlertMonitorLogResolveResponseSerializer,
    UserAlertMonitorLogSerializer,
    UserAlertMonitorLogWriteRequestSerializer,
    UserAlertMonitorLogWriteResponseSerializer,
    UserAlertMonitorLogWriteSerializer,
    UserAlertMonitorMetricOptionsResponseSerializer,
    UserAlertMonitorPreviewGraphSerializer,
    UserAlertMonitorSerializer,
    UserAlertMonitorThresholdPreviewResponseSerializer,
)
from tracer.services.feedback_score_alerts import alert_labels, label_options
from tracer.utils.helper import get_sort_query
from tracer.utils.monitor import (
    TOPIC_METRIC_TYPES,
    MonitorConfigError,
    check_monitor_limit,
    uses_choice_threshold,
)
from tracer.utils.monitor_graphs import (
    MONITOR_GRAPH_METADATA_PG_TIMEOUT_CAP_MS,
    MonitorGraphUnavailable,
    get_graph_data,
    monitor_graph_postgres_budget,
    start_monitor_graph_deadline,
)
from tracer.utils.monitor_preview import get_threshold_preview
from tracer.validators import validate_slack_webhook_url
from tracer.views.agent_answers import for_agent

logger = structlog.get_logger(__name__)

_ALERT_LOG_SORT_FIELDS = frozenset({"created_at", "message"})
_ALERT_LOG_LIST_MAX_PAGE_SIZE = 1_000


def _alert_log_list_bounds(query_params) -> tuple[int, int]:
    """Return bounded ``limit`` and non-negative ``offset`` for bare lists."""
    raw_limit = query_params.get("limit", _ALERT_LOG_LIST_MAX_PAGE_SIZE)
    try:
        requested_limit = int(raw_limit)
    except (TypeError, ValueError):
        requested_limit = _ALERT_LOG_LIST_MAX_PAGE_SIZE
    limit = clamp_page_size(
        max(requested_limit, 1),
        default=_ALERT_LOG_LIST_MAX_PAGE_SIZE,
        max_page_size=_ALERT_LOG_LIST_MAX_PAGE_SIZE,
    )

    try:
        offset = max(int(query_params.get("offset", 0)), 0)
    except (TypeError, ValueError):
        offset = 0
    return limit, offset


def _parse_page_params(query_params, default_size: int = 30) -> tuple[int, int]:
    """Parse pagination params, clamped to sane bounds.

    A negative page_number reaches the queryset slice as a Django ValueError
    ("negative indexing"), which callers mislabel as a parse error or a 500.
    Raises ValueError for non-integer input.
    """
    page_number = int(query_params.get("page_number", 0))
    page_size = int(query_params.get("page_size", default_size))
    return max(page_number, 0), clamp_page_size(max(page_size, 1), default=default_size)


def _apply_monitor_list_filters(
    queryset,
    *,
    search_text,
    project_ids,
    status_filters,
    metric_types,
    eval_template_id: UUID | None = None,
):
    """Filters shared by the alerts list and its ``select_all`` bulk actions."""
    if search_text:
        queryset = queryset.filter(Q(name__icontains=search_text))

    if project_ids:
        queryset = queryset.filter(project_id__in=project_ids)

    if {"triggered", "healthy"} & set(status_filters):
        # A monitor without a project is never evaluated, so it is neither
        # healthy nor triggered; the list labels it ``needs_project``.
        queryset = queryset.filter(project__isnull=False)
        if "triggered" in status_filters and "healthy" not in status_filters:
            queryset = queryset.filter(has_unresolved_logs=True)
        elif "healthy" in status_filters and "triggered" not in status_filters:
            queryset = queryset.filter(has_unresolved_logs=False)

    if metric_types:
        queryset = queryset.filter(metric_type__in=metric_types)

    if eval_template_id:
        # ``metric`` holds the config id as text; match it to a live config
        # of this template in the monitor's own project.
        template_configs = (
            CustomEvalConfig.objects.filter(
                eval_template_id=eval_template_id,
                project_id=OuterRef("project_id"),
                deleted=False,
            )
            .annotate(id_text=Cast("id", CharField()))
            .filter(id_text=Lower(OuterRef("metric")))
        )
        queryset = queryset.filter(
            Exists(template_configs),
            metric_type=MonitorMetricTypeChoices.EVALUATION_METRICS.value,
        )

    return queryset


def _apply_bulk_selection_filters(queryset, data):
    return _apply_monitor_list_filters(
        queryset,
        search_text=data.get("search_text"),
        project_ids=data.get("project_id", []),
        status_filters=data.get("status", []),
        metric_types=data.get("metric_type", []),
    )


def _monitor_list_status(monitor) -> str:
    """Alert-list status: a monitor without a project cannot run."""
    if monitor.project_id is None:
        return "needs_project"
    return "triggered" if monitor.has_unresolved_logs else "healthy"


def _agent_monitor_row(monitor, row, shown_projects) -> dict:
    """One rule for an agent: what it watches, where, and at which threshold."""
    project_id = monitor.project_id
    return {
        "id": row["id"],
        "name": row["name"],
        "project_id": project_id if project_id in shown_projects else None,
        "project_name": shown_projects.get(project_id),
        # The value the metric_type filter takes, and the name people see.
        "metric_type": monitor.metric_type,
        "metric_name": row["metric_name"],
        "filters": row.get("filters"),
        "threshold_type": monitor.threshold_type,
        "threshold_rule": row["threshold_rule"],
        "threshold_operator": monitor.threshold_operator,
        "critical_threshold_value": monitor.critical_threshold_value,
        "warning_threshold_value": monitor.warning_threshold_value,
        "check_every_minutes": monitor.alert_frequency,
        "is_mute": monitor.is_mute,
        "status": _monitor_list_status(monitor),
        "no_of_alerts": monitor.no_of_alerts,
        "last_triggered": (
            monitor.last_triggered.isoformat() if monitor.last_triggered else None
        ),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        # The response contract requires it; an agent reads list_fired_alerts.
        "trends": [],
    }


def _unchanged_destinations(definition, original) -> dict[str, str]:
    """The stored destination secrets a copy keeps: those ``definition`` leaves
    out or repeats masked. An empty value means the copy does not send there.
    The Dynatrace token only goes along to the address it was saved for."""
    kept = {}
    for field in MONITOR_DELIVERY_CREDENTIAL_FIELDS:
        stored = getattr(original, field)
        sent = definition.get(field)
        if stored and (sent is None or sent == mask_delivery_credential(stored)):
            kept[field] = stored
    address = str(definition.get("dynatrace_environment_url") or "").strip()
    stored_address = original.dynatrace_environment_url or ""
    if address.rstrip("/") != stored_address.rstrip("/"):
        kept.pop("dynatrace_api_token", None)
    return kept


class UserAlertMonitorView(
    RefusesSupportWritesMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated, MonitorWritePermission]
    serializer_class = UserAlertMonitorSerializer

    def _current_organization(self):
        # Returns None for unauthenticated requests (e.g. drf-yasg's fake view
        # during OpenAPI generation) or requests without a bound organization.
        return request_organization(self.request)

    def _workspace_scope_q(self, field_name="workspace"):
        workspace = getattr(self.request, "workspace", None)
        if not workspace:
            return no_workspace_q(
                self.request,
                organization=getattr(self.request, "organization", None),
                organization_lookup="organization",
            )
        if getattr(workspace, "is_default", False):
            return (
                Q(**{field_name: workspace})
                | Q(
                    **{
                        f"{field_name}__is_default": True,
                        f"{field_name}__organization": workspace.organization,
                    }
                )
                | Q(**{f"{field_name}__isnull": True})
            )
        return Q(**{field_name: workspace})

    def _visible_observe_projects(self):
        organization = self._current_organization()
        if organization is None:
            return Project.no_workspace_objects.none()
        return Project.no_workspace_objects.filter(
            self._workspace_scope_q("workspace"),
            organization=organization,
            trace_type="observe",
            deleted=False,
        )

    def _base_monitor_queryset(self):
        unresolved_logs = UserAlertMonitorLog.objects.filter(
            alert=OuterRef("pk"), resolved=False
        )
        return (
            super()
            .get_queryset()
            .select_related("organization", "created_by", "project")
            .annotate(
                no_of_alerts=Count("useralertmonitorlog"),
                last_triggered=Max("useralertmonitorlog__created_at"),
                has_unresolved_logs=Exists(unresolved_logs),
            )
        )

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        serializer_obj = getattr(serializer, "child", serializer)
        fields = getattr(serializer_obj, "fields", None)
        if fields and "project" in fields:
            fields["project"].queryset = self._visible_observe_projects()
        return serializer

    def get_queryset(self):
        user_alert_id = self.kwargs.get("pk")
        query_Set = self._base_monitor_queryset()

        if user_alert_id:
            return query_Set.filter(id=user_alert_id)

        search_text = self.request.query_params.get("search_text")
        page_params = getattr(
            self.request, "validated_query_data", self.request.query_params
        )
        page_number, page_size = _parse_page_params(page_params)
        # Only list_monitors validates eval_template_id as a UUID; the root
        # list has no query serializer and ignores it.
        validated_query = getattr(self.request, "validated_query_data", {})
        query_Set = _apply_monitor_list_filters(
            query_Set,
            search_text=search_text,
            project_ids=self.request.query_params.getlist("project_id"),
            status_filters=self.request.query_params.getlist("status"),
            metric_types=self.request.query_params.getlist("metric_type"),
            eval_template_id=validated_query.get("eval_template_id"),
        )

        total_count = query_Set.count()

        sort_by = self.request.query_params.get("sort_by", "created_at")
        sort_direction = self.request.query_params.get("sort_direction", "desc")
        sort_query = get_sort_query(sort_by, sort_direction)

        start = page_number * page_size
        end = start + page_size

        return query_Set.order_by(sort_query)[start:end], total_count

    def list(self, request, *args, **kwargs):
        """Return the paginated root monitor list.

        ``get_queryset`` returns ``(page_queryset, total_count)`` for list
        requests because ``list_monitors`` also needs the total count. DRF's
        default ``list`` expects only a queryset, so keep the root endpoint
        explicit instead of letting DRF serialize the tuple incorrectly.
        """
        # Narrow try: only int parsing belongs to this 400; unrelated
        # ValueErrors from the query path must not be mislabeled.
        try:
            page_number, page_size = _parse_page_params(request.query_params)
        except ValueError:
            return self._gm.bad_request(
                {"pagination": "page_number and page_size must be integers."}
            )

        queryset, total_records = self.get_queryset()
        serializer = self.get_serializer(queryset, many=True)

        return self._gm.success_response(
            {
                "results": serializer.data,
                "metadata": {
                    "total_rows": total_records,
                    "page_number": page_number,
                    "page_size": page_size,
                    "total_pages": math.ceil(total_records / page_size),
                },
            }
        )

    @action(detail=True, methods=["get"], url_path="details")
    def monitor_details(self, request, *args, **kwargs):
        try:
            user_alert_id = kwargs.get("pk")
            user_alert_object = self._base_monitor_queryset().get(id=user_alert_id)
            serializer = UserAlertMonitorDetailSerializer(
                user_alert_object, context={"request": request}
            )

            data = serializer.data

            try:
                page_number, page_size = _parse_page_params(request.query_params)
            except (TypeError, ValueError):
                page_number = 0
                page_size = 10

            # Get and filter logs
            log_types = request.query_params.getlist("type")
            logs_queryset = (
                user_alert_object.useralertmonitorlog_set.select_related(
                    "resolved_by", "resolved_by__organization"
                )
                .all()
                .order_by("-created_at")
            )

            latest_log = logs_queryset.first()
            if latest_log:
                data["last_triggered_at"] = latest_log.created_at
            else:
                data["last_triggered_at"] = None

            # The span this alert has actually fired over, aggregated before the
            # type filter and pagination below. "View Trace" on the alert header
            # has no single fire to scope to, and picking one out of
            # logs["results"] would follow whichever slice the issues grid last
            # requested. Both bounds are nullable on the model, so alerts that
            # fired before those columns existed yield None rather than a
            # half-open range.
            window = logs_queryset.aggregate(
                start=Min("time_window_start"), end=Max("time_window_end")
            )
            data["window_start"] = window["start"]
            data["window_end"] = window["end"]

            if log_types:
                logs_queryset = logs_queryset.filter(type__in=log_types)

            search_text = (request.query_params.get("search_text") or "").strip()
            if search_text:
                logs_queryset = logs_queryset.filter(message__icontains=search_text)

            sort_by = request.query_params.get("sort_by")
            if sort_by in _ALERT_LOG_SORT_FIELDS:
                prefix = (
                    "" if request.query_params.get("sort_direction") == "asc" else "-"
                )
            else:
                sort_by = "created_at"
                prefix = "-"
            logs_queryset = logs_queryset.order_by(f"{prefix}{sort_by}", "id")

            # Get total count before slicing
            total_logs = logs_queryset.count()

            # Slice for pagination
            start_index = page_number * page_size
            end_index = start_index + page_size
            paginated_logs_qs = logs_queryset[start_index:end_index]

            log_serializer = UserAlertMonitorLogSerializer(paginated_logs_qs, many=True)

            total_pages = math.ceil(total_logs / page_size) if page_size > 0 else 0

            data["logs"] = {
                "results": log_serializer.data,
                "metadata": {
                    "total_rows": total_logs,
                    "page_number": page_number,
                    "page_size": page_size,
                    "total_pages": total_pages,
                },
            }

            return self._gm.success_response(data)
        except (Http404, PermissionDenied):
            raise
        except UserAlertMonitor.DoesNotExist:
            return self._gm.not_found(get_error_message("MONITOR_NOT_FOUND"))
        except (ValidationError, ValueError):
            return self._gm.bad_request("Invalid alert ID.")
        except Exception as e:
            # Server-side failure: 5xx, not a 400 that reads as a client bug.
            logger.error(f"Failed to get monitor details: {e}", exc_info=True)
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_MONITOR")
            )

    def delete(self, request, *args, **kwargs):
        try:
            try:
                select_all = drf_serializers.BooleanField().to_internal_value(
                    request.data.get("select_all", False)
                )
            except drf_serializers.ValidationError:
                return self._gm.bad_request("'select_all' must be a boolean.")
            exclude_ids = request.data.get("exclude_ids", [])
            ids = request.data.get("ids", [])

            if select_all and ids:
                return self._gm.bad_request(
                    "Cannot provide both 'select_all' and 'ids'."
                )

            if not select_all and not ids:
                return self._gm.bad_request(
                    "A list of IDs or select_all flag is required for deletion"
                )

            user_alert_objects = self._base_monitor_queryset()

            if select_all:
                filters = UserAlertMonitorBulkSelectionFilterSerializer(
                    data=request.data
                )
                if not filters.is_valid():
                    return self._gm.bad_request(filters.errors)
                user_alert_objects = _apply_bulk_selection_filters(
                    user_alert_objects, filters.validated_data
                )
                if exclude_ids:
                    user_alert_objects = user_alert_objects.exclude(id__in=exclude_ids)
            else:
                user_alert_objects = user_alert_objects.filter(id__in=ids)

            matching_ids = list(user_alert_objects.values_list("id", flat=True))
            if not matching_ids:
                return self._gm.bad_request(
                    "No User Alerts found for the provided criteria"
                )

            # Update on the un-annotated queryset: _base_monitor_queryset()
            # attaches Count/Max aggregates, which Django rejects in UPDATE.
            deleted_count = (
                super()
                .get_queryset()
                .filter(id__in=matching_ids)
                .update(deleted=True, deleted_at=timezone.now())
            )

            return self._gm.success_response(
                {"message": f"{deleted_count} User Alerts deleted successfully"}
            )
        except (ValidationError, ValueError):
            return self._gm.bad_request("Invalid alert ID.")
        except Exception as e:
            return self._gm.internal_server_error_response(
                f"Error occurred while deleting User Alerts: {str(e)}"
            )

    # Server-owned fields (last_checked_at/logs/deleted/deleted_at) are
    # enforced as read_only on the serializer; only scope fields need view
    # handling here.
    def _scope_safe_update_data(self, request, instance, *, partial):
        data = request.data.copy()
        data.pop("organization", None)
        data.pop("workspace", None)
        data.pop("created_by", None)
        if not partial:
            data["organization"] = str(instance.organization_id)
            if instance.workspace_id:
                data["workspace"] = str(instance.workspace_id)
            if instance.created_by_id:
                data["created_by"] = str(instance.created_by_id)
        return data

    def _update_monitor(self, request, *, partial):
        try:
            with transaction.atomic():
                instance = self.get_object()
                # Lock and re-read the row: the save below writes every
                # column, so a recipient removed by an unsubscribe link while
                # this request ran would otherwise be put back.
                instance = (
                    UserAlertMonitor.no_workspace_objects.select_for_update().get(
                        pk=instance.pk
                    )
                )
                data = self._scope_safe_update_data(request, instance, partial=partial)
                allow_resubscribe = bool(data.pop("allow_resubscribe", False))
                if (
                    "notification_emails" in data
                    and isinstance(data["notification_emails"], list)
                    and not allow_resubscribe
                ):
                    current_lower = {
                        e.strip().lower()
                        for e in (instance.notification_emails or [])
                        if isinstance(e, str)
                    }
                    unsubscribed_lower = {
                        entry.get("email", "").strip().lower()
                        for entry in (instance.logs or [])
                        if isinstance(entry, dict)
                        and entry.get("type") == "UNSUBSCRIBE"
                        and isinstance(entry.get("email"), str)
                    } - current_lower
                    if unsubscribed_lower:
                        data["notification_emails"] = [
                            e
                            for e in data["notification_emails"]
                            if not (
                                isinstance(e, str)
                                and e.strip().lower() in unsubscribed_lower
                            )
                        ]

                serializer = self.get_serializer(instance, data=data, partial=partial)
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)
                updated_instance = serializer.save()
                updated_instance.logs.append(
                    {
                        "timestamp": timezone.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        "message": f"Monitor {updated_instance.name} has been updated",
                        "type": "INFO",
                    }
                )
                updated_instance.save(update_fields=["logs"])
                return self._gm.success_response(serializer.data)
        except (Http404, UserAlertMonitor.DoesNotExist):
            return self._gm.not_found(get_error_message("MONITOR_NOT_FOUND"))
        except ValidationError as exc:
            detail = (
                exc.message_dict
                if hasattr(exc, "message_dict")
                else {"slack_webhook_url": exc.messages}
            )
            return self._gm.bad_request(detail)
        except Exception as e:
            traceback.print_exc()
            logger.info(f"Error occurred while updating Alert Monitor: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_UPDATE_ALERT"))

    def _get_batch_trend_data(
        self, monitor_objs, step: timedelta = timedelta(days=1)
    ) -> dict:
        """Compute 7-day trend buckets for all monitors on a page in one query."""
        end_date = timezone.now()
        start_date = end_date - timedelta(days=7)
        num_buckets = int(math.ceil((end_date - start_date) / step))
        monitor_ids = [m.id for m in monitor_objs]
        if not monitor_ids or num_buckets <= 0:
            return {mid: [] for mid in monitor_ids}

        buckets_by_monitor = {mid: [0] * num_buckets for mid in monitor_ids}
        start_epoch = start_date.timestamp()
        step_seconds = step.total_seconds()
        rows = (
            UserAlertMonitorLog.objects.filter(
                alert_id__in=monitor_ids,
                created_at__gte=start_date,
                created_at__lt=end_date,
                deleted=False,
            )
            .annotate(
                bucket_index=ExpressionWrapper(
                    Floor(
                        (
                            Extract("created_at", "epoch", output_field=FloatField())
                            - Value(start_epoch)
                        )
                        / Value(step_seconds)
                    ),
                    output_field=IntegerField(),
                )
            )
            .order_by()
            .values("alert_id", "bucket_index")
            .annotate(count=Count("id"))
        )
        for row in rows:
            idx = row["bucket_index"]
            if idx is not None:
                bucket_idx = int(idx)
                if 0 <= bucket_idx < num_buckets:
                    buckets_by_monitor[row["alert_id"]][bucket_idx] = row["count"]

        midpoints = [
            (start_date + (i * step) + (step / 2)).isoformat()
            for i in range(num_buckets)
        ]
        return {
            mid: [
                {"timestamp": midpoints[i], "count": counts[i]}
                for i in range(num_buckets)
            ]
            for mid, counts in buckets_by_monitor.items()
        }

    def _get_trend_data(self, monitor_obj, step: timedelta = timedelta(days=1)):
        """Calculate trend data for a monitor over the last 7 days."""
        return self._get_batch_trend_data([monitor_obj], step=step).get(
            monitor_obj.id, []
        )

    @validated_request(request_serializer=UserAlertMonitorBulkMuteRequestSerializer)
    @action(detail=False, methods=["post"], url_path="bulk-mute")
    def bulk_mute(self, request, *args, **kwargs):
        try:
            ids = request.data.get("ids", [])
            is_mute = request.validated_data.get("is_mute", True)
            select_all = request.validated_data.get("select_all", False)
            exclude_ids = request.data.get("exclude_ids", [])

            if select_all and ids:
                return self._gm.bad_request(
                    "Cannot provide both 'select_all' and 'ids'."
                )

            if not select_all and not ids:
                return self._gm.bad_request(
                    "A list of alert IDs or select_all flag is required."
                )

            user_alert_objects = self._base_monitor_queryset()

            if select_all:
                user_alert_objects = _apply_bulk_selection_filters(
                    user_alert_objects, request.validated_data
                )
                if exclude_ids:
                    user_alert_objects = user_alert_objects.exclude(id__in=exclude_ids)
            else:
                user_alert_objects = user_alert_objects.filter(id__in=ids)

            matching_ids = list(user_alert_objects.values_list("id", flat=True))
            if not matching_ids:
                return self._gm.bad_request(
                    "No User Alerts found for the provided criteria."
                )

            # Update on the un-annotated queryset: _base_monitor_queryset()
            # attaches Count/Max aggregates, which Django rejects in UPDATE.
            if is_mute:
                updated_count = (
                    super()
                    .get_queryset()
                    .filter(id__in=matching_ids)
                    .update(is_mute=True)
                )
            else:
                # Bulk updates skip Model.save(). Check the same locked rows
                # that will be enabled, before changing any of the selection.
                unannotated = super().get_queryset().filter(id__in=matching_ids)
                if hasattr(unannotated, "select_for_update"):
                    selected = UserAlertMonitor.objects.filter(pk__in=matching_ids)
                    with transaction.atomic():
                        rows = (
                            selected.select_for_update(of=("self",))
                            .order_by("pk")
                            .only("pk", "is_mute", "slack_webhook_url")
                        )
                        selected_ids = []
                        for monitor in rows.iterator():
                            if monitor.is_mute:
                                validate_slack_webhook_url(monitor.slack_webhook_url)
                            selected_ids.append(monitor.pk)
                        updated_count = UserAlertMonitor.objects.filter(
                            pk__in=selected_ids
                        ).update(is_mute=False)
                else:
                    updated_count = unannotated.update(is_mute=False)

            action_str = "muted" if is_mute else "unmuted"
            return self._gm.success_response(
                {
                    "message": f"{updated_count} User Alerts have been {action_str} successfully."
                }
            )
        except ValidationError as exc:
            return self._gm.bad_request({"slack_webhook_url": exc.messages})
        except Exception as e:
            return self._gm.internal_server_error_response(
                f"Error occurred while updating User Alerts: {str(e)}"
            )

    @validated_request(
        query_serializer=UserAlertMonitorListQuerySerializer,
        auto_schema=ExplicitQueryAutoSchema,
        responses={
            200: UserAlertMonitorListResponseSerializer,
            400: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    def list_monitors(self, request, *args, **kwargs):
        page_size = request.validated_query_data["page_size"]
        if for_agent(request):
            known = MonitorMetricTypeChoices.values
            wrong = set(request.validated_query_data.get("metric_type", [])) - set(
                known
            )
            if wrong:
                return self._gm.bad_request(
                    f"{sorted(wrong)[0]!r} is not a metric_type. "
                    f"Use one of: {', '.join(known)}."
                )
        try:
            queryset, total_records = self.get_queryset()
            monitor_objs = list(queryset)
            serializer = self.get_serializer(monitor_objs, many=True)
            monitors = serializer.data
            # A rule from before rules had a workspace can be on a project of another one.
            shown_projects = dict(
                self._visible_observe_projects()
                .filter(id__in={monitor.project_id for monitor in monitor_objs})
                .values_list("id", "name")
            )
            if for_agent(request):
                return self._gm.success_response(
                    {
                        "column_config": [],
                        "table": [
                            _agent_monitor_row(monitor, row, shown_projects)
                            for monitor, row in zip(monitor_objs, monitors, strict=True)
                        ],
                        "metadata": {
                            "total_rows": total_records,
                            "total_pages": math.ceil(total_records / page_size),
                        },
                    }
                )
            trends_by_id = self._get_batch_trend_data(monitor_objs)
            response = {}
            column_config = [
                {"id": "name", "name": "Alert Name", "is_visible": True},
                {"id": "trends", "name": "Trends", "is_visible": False},
                {"id": "created_at", "name": "Created At", "is_visible": True},
                {"id": "updated_at", "name": "Updated At", "is_visible": True},
                {"id": "metric_type", "name": "Metric Type", "is_visible": True},
                {"id": "filters", "name": "Filters", "is_visible": False},
                {"id": "status", "name": "Status", "is_visible": True},
                {"id": "no_of_alerts", "name": "No. of Alerts", "is_visible": True},
                {
                    "id": "last_triggered",
                    "name": "Last Triggered",
                    "is_visible": True,
                },
            ]
            response["column_config"] = column_config
            table_data = []

            for monitor_obj, monitor_dict in zip(monitor_objs, monitors, strict=False):
                trend_data = trends_by_id.get(monitor_obj.id, [])
                project_id = monitor_obj.project_id
                result = {
                    "id": monitor_dict["id"],
                    "name": monitor_dict["name"],
                    "created_at": monitor_dict["created_at"],
                    "updated_at": monitor_dict["updated_at"],
                    "metric_type": monitor_dict["metric_name"],
                    "filters": monitor_dict.get("filters"),
                    "status": _monitor_list_status(monitor_obj),
                    "no_of_alerts": monitor_obj.no_of_alerts,
                    "last_triggered": monitor_obj.last_triggered,
                    "is_mute": monitor_obj.is_mute,
                    "threshold_type": monitor_dict["threshold_type"],
                    "threshold_rule": monitor_dict["threshold_rule"],
                    "threshold_operator": monitor_obj.threshold_operator,
                    "critical_threshold_value": monitor_obj.critical_threshold_value,
                    "warning_threshold_value": monitor_obj.warning_threshold_value,
                    "project_id": project_id if project_id in shown_projects else None,
                    "project_name": shown_projects.get(project_id),
                    "trends": trend_data,
                }
                table_data.append(result)

            response["table"] = table_data

            response["metadata"] = {
                "total_rows": total_records,
                "total_pages": math.ceil(total_records / page_size),
            }

            return self._gm.success_response(response)

        except Exception as e:
            # Server-side failure: log the detail, return a generic 5xx (a 400
            # with raw str(e) both misclassifies it and leaks internals).
            logger.error("monitor_list_failed", error=str(e), exc_info=True)
            return self._gm.internal_server_error_response(
                "Failed to fetch monitors list"
            )

    @validated_request(
        request_serializer=UserAlertMonitorSerializer,
        strict_request_validation=False,
        responses={
            200: UserAlertMonitorCreateResponseSerializer,
            402: UserAlertMonitorEntitlementResponseSerializer,
        },
    )
    def create(self, request, *args, **kwargs):
        org = request_organization(request)
        if org is None:
            return self._gm.forbidden_response("Organization context is required.")
        check_monitor_limit(org)

        try:
            data = request.data.copy()
            data["organization"] = org.id
            if getattr(request, "workspace", None):
                data["workspace"] = request.workspace.id
            data["created_by"] = request.user.id

            serializer = self.get_serializer(data=data)
            if serializer.is_valid():
                # logs is read_only on the serializer; seed it server-side.
                user_alert = serializer.save(
                    logs=[
                        {
                            "timestamp": timezone.now().strftime(
                                "%Y-%m-%dT%H:%M:%S.%fZ"
                            ),
                            "message": f"Monitor {data.get('name')} has been created",
                            "type": "INFO",
                        }
                    ]
                )

                return self._gm.success_response(
                    f"{user_alert.name} alert created successfully"
                )
            else:
                return self._gm.bad_request(serializer.errors)
        except Exception:
            logger.exception("user_alert_monitor_create_failed")
            return self._gm.internal_server_error_response(
                "Failed to create alert. Please try again."
            )

    @validated_request(
        request_serializer=UserAlertMonitorSerializer,
        strict_request_validation=False,
    )
    def update(self, request, *args, **kwargs):
        return self._update_monitor(request, partial=False)

    @validated_request(
        request_serializer=UserAlertMonitorSerializer,
        partial_request_validation=True,
        strict_request_validation=False,
    )
    def partial_update(self, request, *args, **kwargs):
        return self._update_monitor(request, partial=True)

    @validated_request(
        request_serializer=UserAlertMonitorDuplicateSerializer,
        responses={
            200: UserAlertMonitorDuplicateResponseSerializer,
            400: ApiErrorResponseSerializer,
            402: UserAlertMonitorEntitlementResponseSerializer,
            404: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="duplicate")
    def duplicate(self, request, *args, **kwargs):
        data = request.validated_data
        org = request_organization(request)
        if org is None:
            return self._gm.forbidden_response("Organization context is required.")
        # A copy is one more alert, so the plan's number of alerts counts here
        # as it does for a new one.
        check_monitor_limit(org)
        try:
            monitor = self._base_monitor_queryset().get(
                id=data["id"],
            )
        except UserAlertMonitor.DoesNotExist:
            return self._gm.not_found(get_error_message("MONITOR_NOT_FOUND"))

        new_name = data["name"]
        if (
            self._base_monitor_queryset()
            .filter(
                project=monitor.project,
                name=new_name,
            )
            .exists()
        ):
            return self._gm.bad_request(
                {"name": f"An alert with the name '{new_name}' already exists."}
            )

        duplicate_log = {
            "timestamp": timezone.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "message": f"Monitor {new_name} has been duplicated from {monitor.name}",
            "type": "INFO",
        }
        if "definition" in data:
            return self._duplicate_with_definition(
                request, org, monitor, data["definition"], new_name, duplicate_log
            )

        try:
            validate_slack_webhook_url(monitor.slack_webhook_url)
        except ValidationError as exc:
            return self._gm.bad_request({"slack_webhook_url": exc.messages})

        threshold_metric_value = monitor.threshold_metric_value
        if (
            monitor.metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS.value
            and monitor.metric
        ):
            eval_config = (
                CustomEvalConfig.objects.filter(
                    id=monitor.metric,
                    project=monitor.project,
                    deleted=False,
                )
                .select_related("eval_template")
                .first()
            )
            if eval_config and not uses_choice_threshold(eval_config.eval_template):
                threshold_metric_value = None

        duplicated_monitor = UserAlertMonitor.objects.create(
            organization=org,
            workspace=monitor.workspace,
            project=monitor.project,
            created_by=request.user,
            name=new_name,
            metric_type=monitor.metric_type,
            metric=monitor.metric,
            threshold_operator=monitor.threshold_operator,
            threshold_type=monitor.threshold_type,
            threshold_metric_value=threshold_metric_value,
            critical_threshold_value=monitor.critical_threshold_value,
            warning_threshold_value=monitor.warning_threshold_value,
            alert_frequency=monitor.alert_frequency,
            auto_threshold_time_window=monitor.auto_threshold_time_window,
            # A copy reads its thresholds in the meaning the original's are in.
            threshold_rule=monitor.threshold_rule,
            anomaly_std_multiplier=monitor.anomaly_std_multiplier,
            anomaly_history_periods=monitor.anomaly_history_periods,
            notification_emails=monitor.notification_emails,
            slack_webhook_url=monitor.slack_webhook_url,
            slack_notes=monitor.slack_notes,
            webhook_url=monitor.webhook_url,
            pagerduty_routing_key=monitor.pagerduty_routing_key,
            dynatrace_environment_url=monitor.dynatrace_environment_url,
            dynatrace_api_token=monitor.dynatrace_api_token,
            is_mute=False,
            filters=monitor.filters,
            logs=[duplicate_log],
        )
        return self._gm.success_response(
            {
                "id": str(duplicated_monitor.id),
                "message": f"{duplicated_monitor.name} duplicated successfully",
            }
        )

    def _duplicate_with_definition(
        self,
        request,
        org,
        source: UserAlertMonitor,
        definition: dict,
        new_name: str,
        duplicate_log: dict,
    ):
        """Save an edited copy; a secret that is masked, blank or left out
        resolves from ``source``."""
        payload = {
            # The form shows no field for these two.
            "anomaly_std_multiplier": source.anomaly_std_multiplier,
            "anomaly_history_periods": source.anomaly_history_periods,
            **definition,
            **_unchanged_destinations(definition, source),
            "name": new_name,
            "project": source.project_id,
            "organization": org.id,
            "workspace": source.workspace_id,
            "created_by": request.user.id,
            "is_mute": False,
        }
        try:
            serializer = self.get_serializer(data=payload)
            serializer.context["secret_source"] = source
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            duplicated_monitor = serializer.save(logs=[duplicate_log])
        except Exception:
            logger.exception("user_alert_monitor_duplicate_failed")
            return self._gm.internal_server_error_response(
                "Failed to duplicate alert. Please try again."
            )
        return self._gm.success_response(
            {
                "id": str(duplicated_monitor.id),
                "message": f"{duplicated_monitor.name} duplicated successfully",
            }
        )

    @swagger_auto_schema(
        responses={
            200: UserAlertMonitorMetricOptionsResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"], url_path="metric-options")
    def metric_options(self, request, *args, **kwargs):
        try:
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            project_id = request.query_params.get("project_id")
            if not project_id:
                return self._gm.bad_request({"project_id": "This field is required."})
            project = self._visible_observe_projects().filter(id=project_id).first()
            if not project:
                return self._gm.not_found("Project not found")

            system_options = [
                {
                    "id": value,
                    "name": label,
                    "metric_type": value,
                    "output_type": "system_metric",
                }
                for value, label in MonitorMetricTypeChoices.choices
                if value
                not in {
                    MonitorMetricTypeChoices.EVALUATION_METRICS.value,
                    MonitorMetricTypeChoices.DERIVED_METRIC.value,
                    MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
                    # Added on a topic page, never from this list.
                    *TOPIC_METRIC_TYPES,
                }
            ]
            # A feedback score alert watches one label, so each label is an
            # option of its own: its id is the alert's ``metric``.
            label_choices = [
                {
                    "id": str(label.id),
                    "name": label.name,
                    "metric_type": MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
                    "output_type": label.type,
                    "choices": label_options(label),
                }
                for label in alert_labels(project, org)
            ]

            eval_options = [
                {
                    "id": str(eval_config.id),
                    "name": eval_config.name or str(eval_config.id),
                    "metric_type": MonitorMetricTypeChoices.EVALUATION_METRICS.value,
                    "output_type": (eval_config.eval_template.config or {}).get(
                        "output", ""
                    ),
                }
                for eval_config in CustomEvalConfig.objects.select_related(
                    "eval_template"
                ).filter(
                    project=project,
                    project__organization=org,
                    deleted=False,
                    eval_template__deleted=False,
                )
            ]

            return self._gm.success_response(
                system_options + eval_options + label_choices
            )
        except Exception as e:
            logger.error(f"Failed to get monitor metric options: {e}", exc_info=True)
            return self._gm.bad_request(get_error_message("FAILED_TO_GET_MONITOR"))

    def _threshold_preview(self, request, *, editing=False):
        deadline = start_monitor_graph_deadline()
        try:
            with monitor_graph_postgres_budget(
                deadline, timeout_cap_ms=MONITOR_GRAPH_METADATA_PG_TIMEOUT_CAP_MS
            ):
                # The detail route validates edits against the visible saved
                # instance (including name uniqueness), without saving it.
                instance = self.get_object() if editing else None
                if instance is not None:
                    data = self._scope_safe_update_data(
                        request, instance, partial=False
                    )
                else:
                    org = self._current_organization()
                    if org is None:
                        return self._gm.forbidden_response(
                            "Organization context is required."
                        )
                    data = request.data.copy()
                    data["organization"] = org.id
                    data.pop("workspace", None)
                    if getattr(request, "workspace", None):
                        data["workspace"] = request.workspace.id
                    data["created_by"] = request.user.id
                    # A preview never delivers; a duplicate's form holds masked
                    # destinations that only its save can resolve.
                    for field in (
                        *MONITOR_DELIVERY_CREDENTIAL_FIELDS,
                        "dynatrace_environment_url",
                    ):
                        data.pop(field, None)
                serializer = self.get_serializer(instance, data=data)
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)
                # Model defaults match creation; serializer defaults/validation
                # match save. No model save, alert log or notification runs.
                monitor = copy(instance) if instance is not None else UserAlertMonitor()
                for field, value in serializer.validated_data.items():
                    setattr(monitor, field, value)
            return self._gm.success_response(
                get_threshold_preview(monitor, deadline=deadline)
            )
        except (Http404, PermissionDenied):
            raise
        except MonitorConfigError as exc:
            return self._gm.bad_request(f"Invalid monitor configuration: {exc}")
        except MonitorGraphUnavailable:
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Monitor preview is temporarily unavailable. Please retry.",
                code="monitor_preview_unavailable",
            )
        except Exception:  # noqa: BLE001 - request boundary; return sanitized 500
            logger.exception("monitor_threshold_preview_failed")
            return self._gm.internal_server_error_response("Failed to preview monitor")

    @validated_request(
        request_body=UserAlertMonitorSerializer,
        responses={
            200: UserAlertMonitorThresholdPreviewResponseSerializer,
            400: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"], url_path="preview")
    def preview(self, request, *args, **kwargs):
        """Preview an unsaved definition over at most seven days / 168 intervals."""
        return self._threshold_preview(request)

    @validated_request(
        request_body=UserAlertMonitorSerializer,
        responses={
            200: UserAlertMonitorThresholdPreviewResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["post"], url_path="preview")
    def preview_edit(self, request, *args, **kwargs):
        """Preview unsaved edits without changing the saved monitor."""
        return self._threshold_preview(request, editing=True)

    @validated_request(
        request_body=UserAlertMonitorPreviewGraphSerializer,
        responses={
            200: UserAlertMonitorGraphResponseSerializer,
            400: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"], url_path="preview-graph")
    def preview_graph(self, request, *args, **kwargs):
        """
        Returns time-series data for a temporary monitor's metric, suitable for graphing a preview.
        Accepts monitor configuration in the request body.
        """
        deadline = start_monitor_graph_deadline()
        try:
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            data = request.data.copy()
            data["organization"] = org.id
            if getattr(request, "workspace", None):
                data["workspace"] = request.workspace.id

            # Remove the name , we don't need to validate it for preview
            if "name" in data:
                del data["name"]

            serializer = self.get_serializer(data=data)
            serializer.fields["name"].required = False

            with monitor_graph_postgres_budget(
                deadline,
                timeout_cap_ms=MONITOR_GRAPH_METADATA_PG_TIMEOUT_CAP_MS,
            ):
                if serializer.is_valid():
                    validated_data = serializer.validated_data
                else:
                    return self._gm.bad_request(serializer.errors)

            # Create a non-persistent monitor instance
            monitor = UserAlertMonitor(**validated_data)

            end_time_str = request.query_params.get("end_date")
            start_time_str = request.query_params.get("start_date")

            try:
                start_time = (
                    datetime.fromisoformat(start_time_str) if start_time_str else None
                )
                end_time = (
                    datetime.fromisoformat(end_time_str) if end_time_str else None
                )
            except ValueError as e:
                return self._gm.bad_request(f"Invalid date parameter: {e}")

            bucket_seconds_raw = request.query_params.get("bucket_seconds")
            bucket_seconds = None
            if bucket_seconds_raw is not None and bucket_seconds_raw != "":
                try:
                    bucket_seconds = int(bucket_seconds_raw)
                except (TypeError, ValueError):
                    return self._gm.bad_request("Invalid bucket_seconds parameter")
                if bucket_seconds <= 0:
                    return self._gm.bad_request(
                        "bucket_seconds must be a positive integer"
                    )

            graph_data = get_graph_data(
                monitor=monitor,
                time_window_start=start_time,
                time_window_end=end_time,
                bucket_seconds=bucket_seconds,
                deadline=deadline,
            )

            return self._gm.success_response(graph_data)

        except MonitorConfigError as e:
            # Invalid user-supplied config (e.g. bad filters) — a client error.
            return self._gm.bad_request(f"Invalid monitor configuration: {e}")
        except MonitorGraphUnavailable:
            logger.warning("monitor_preview_graph_unavailable")
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Monitor graph data is temporarily unavailable. Please retry.",
                code="monitor_graph_unavailable",
            )
        except Exception as e:
            logger.error(
                f"Failed to get monitor preview graph data: {e}", exc_info=True
            )
            # Generic body: raw CH errors can leak hosts/SQL to the client.
            return self._gm.internal_server_error_response(
                "Failed to get monitor preview"
            )

    @validated_request(
        responses={
            200: UserAlertMonitorGraphResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
        }
    )
    @action(detail=True, methods=["get"], url_path="graph")
    def graph_data(self, request, *args, **kwargs):
        """
        Returns time-series data for a monitor's metric, suitable for graphing.

        Accepts `start_date` and `end_date` query parameters (ISO 8601 format).
        If not provided, it defaults to the last 7 days.
        """
        deadline = start_monitor_graph_deadline()
        try:
            with monitor_graph_postgres_budget(
                deadline,
                timeout_cap_ms=MONITOR_GRAPH_METADATA_PG_TIMEOUT_CAP_MS,
            ):
                monitor = self.get_object()

            # Get the time window from query params, with sane defaults.
            end_time_str = request.query_params.get("end_date")
            start_time_str = request.query_params.get("start_date")

            try:
                start_time = (
                    datetime.fromisoformat(start_time_str) if start_time_str else None
                )
                end_time = (
                    datetime.fromisoformat(end_time_str) if end_time_str else None
                )
            except ValueError as e:
                return self._gm.bad_request(f"Invalid date parameter: {e}")

            # Call the graphing utility function to get the bucketed data.
            bucket_seconds_raw = request.query_params.get("bucket_seconds")
            bucket_seconds = None
            if bucket_seconds_raw is not None and bucket_seconds_raw != "":
                try:
                    bucket_seconds = int(bucket_seconds_raw)
                except (TypeError, ValueError):
                    return self._gm.bad_request("Invalid bucket_seconds parameter")
                if bucket_seconds <= 0:
                    return self._gm.bad_request(
                        "bucket_seconds must be a positive integer"
                    )

            graph_data = get_graph_data(
                monitor=monitor,
                time_window_start=start_time,
                time_window_end=end_time,
                bucket_seconds=bucket_seconds,
                deadline=deadline,
            )

            return self._gm.success_response(graph_data)

        except (Http404, PermissionDenied):
            # get_object()'s not-found / permission errors keep DRF semantics.
            raise
        except MonitorConfigError as e:
            # Invalid stored config (e.g. bad filters) — a client-fixable error.
            return self._gm.bad_request(f"Invalid monitor configuration: {e}")
        except UserAlertMonitor.DoesNotExist:
            return self._gm.not_found(get_error_message("MONITOR_NOT_FOUND"))
        except MonitorGraphUnavailable:
            logger.warning("monitor_graph_unavailable")
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Monitor graph data is temporarily unavailable. Please retry.",
                code="monitor_graph_unavailable",
            )
        except Exception as e:
            # CH/query failures are server-side; 400 would mask them as client bugs.
            logger.error(f"Failed to get monitor graph data: {e}", exc_info=True)
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_MONITOR")
            )


class UserAlertMonitorLogView(BaseModelViewSetMixin, ModelViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated, MonitorWritePermission]
    serializer_class = UserAlertMonitorLogSerializer

    def _current_organization(self):
        return request_organization(self.request)

    def _workspace_scope_q(self):
        workspace = getattr(self.request, "workspace", None)
        if not workspace:
            return no_workspace_q(
                self.request,
                organization=getattr(self.request, "organization", None),
                organization_lookup="alert__organization",
            )
        if getattr(workspace, "is_default", False):
            return (
                Q(alert__workspace=workspace)
                | Q(
                    alert__workspace__is_default=True,
                    alert__workspace__organization=workspace.organization,
                )
                | Q(alert__workspace__isnull=True)
            )
        return Q(alert__workspace=workspace)

    def _alert_workspace_scope_q(self):
        workspace = getattr(self.request, "workspace", None)
        if not workspace:
            return no_workspace_q(
                self.request,
                organization=getattr(self.request, "organization", None),
                organization_lookup="organization",
            )
        if getattr(workspace, "is_default", False):
            return (
                Q(workspace=workspace)
                | Q(
                    workspace__is_default=True,
                    workspace__organization=workspace.organization,
                )
                | Q(workspace__isnull=True)
            )
        return Q(workspace=workspace)

    def _visible_alert_queryset(self):
        organization = self._current_organization()
        if organization is None:
            return UserAlertMonitor.objects.none()
        return UserAlertMonitor.objects.filter(
            self._alert_workspace_scope_q(),
            organization=organization,
            deleted=False,
        )

    def get_serializer_class(self):
        if self.action in {"create", "update", "partial_update"}:
            return UserAlertMonitorLogWriteSerializer
        if self.action == "list" and for_agent(getattr(self, "request", None)):
            return AgentAlertLogSerializer
        return super().get_serializer_class()

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        serializer_obj = getattr(serializer, "child", serializer)
        fields = getattr(serializer_obj, "fields", None)
        if fields and "alert" in fields:
            fields["alert"].queryset = self._visible_alert_queryset()
        return serializer

    def get_queryset(self):
        organization = self._current_organization()
        if organization is None:
            return super().get_queryset().none()
        queryset = (
            super()
            .get_queryset()
            .select_related("resolved_by", "resolved_by__organization", "alert")
            .filter(
                self._workspace_scope_q(),
                alert__organization=organization,
            )
        )
        if for_agent(self.request):
            # An alert of a rule without a workspace can be on a project of another one.
            shown = Project.no_workspace_objects.filter(
                self._alert_workspace_scope_q(),
                id=OuterRef("alert__project_id"),
                organization=organization,
                trace_type="observe",
                deleted=False,
            )
            queryset = queryset.select_related("alert__project").annotate(
                project_is_shown=Exists(shown)
            )
        return queryset

    @validated_request(
        request_serializer=UserAlertMonitorLogWriteRequestSerializer,
        responses={
            201: UserAlertMonitorLogWriteResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
    )
    def create(self, request, *args, **kwargs):
        return super().create(request, *args, **kwargs)

    @validated_request(
        request_serializer=UserAlertMonitorLogWriteRequestSerializer,
        responses={
            200: UserAlertMonitorLogWriteResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
    )
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def _update_log(self, request, *args, partial=False, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(
            instance,
            data=request.data,
            partial=partial,
        )
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)

        if getattr(instance, "_prefetched_objects_cache", None):
            instance._prefetched_objects_cache = {}

        return Response(serializer.data)

    @validated_request(
        request_serializer=UserAlertMonitorLogWriteRequestSerializer,
        responses={
            200: UserAlertMonitorLogWriteResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
        partial_request_validation=True,
    )
    def partial_update(self, request, *args, **kwargs):
        return self._update_log(request, *args, partial=True, **kwargs)

    @action(detail=False, methods=["get"], url_path="all")
    def list_all(self, request, *args, **kwargs):
        try:
            limit, offset = _alert_log_list_bounds(request.query_params)
            queryset = self.get_queryset()[offset : offset + limit]
            serializer = self.get_serializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            return self._gm.bad_request(f"Error listing all logs: {str(e)}")

    @action(detail=True, methods=["get"], url_path="list")
    def list_for_alert(self, request, pk=None):
        try:
            limit, offset = _alert_log_list_bounds(request.query_params)
            queryset = self.get_queryset().filter(alert_id=pk)[offset : offset + limit]
            serializer = self.get_serializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            return self._gm.bad_request(f"Error listing logs for alert: {str(e)}")

    @validated_request(
        request_serializer=UserAlertMonitorLogResolveRequestSerializer,
        responses={
            200: UserAlertMonitorLogResolveResponseSerializer,
            400: ApiErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"], url_path="resolve")
    def mark_as_resolved(self, request, *args, **kwargs):
        try:
            validated_data = getattr(request, "validated_data", {})
            log_ids = validated_data.get("log_ids", [])
            select_all = validated_data.get("select_all", False)
            exclude_ids = validated_data.get("exclude_ids", [])

            if select_all and log_ids:
                return self._gm.bad_request(
                    "Cannot provide both 'select_all' and 'log_ids'."
                )

            if not select_all and not log_ids:
                return self._gm.bad_request(
                    "A list of log IDs or select_all flag is required for resolution"
                )

            log_entries = self.get_queryset()

            if select_all:
                if exclude_ids:
                    log_entries = log_entries.exclude(id__in=exclude_ids)
            else:
                log_entries = log_entries.filter(id__in=log_ids)

            if not log_entries.exists():
                return self._gm.bad_request(
                    "No log entries found for the provided criteria"
                )

            updated_count = log_entries.update(
                resolved=True, resolved_at=timezone.now(), resolved_by=request.user
            )

            return self._gm.success_response(
                f"{updated_count} log entries marked as resolved successfully"
            )
        except Exception as e:
            return self._gm.bad_request(f"Error resolving logs: {str(e)}")


UserAlertMonitorView.preview._read_query_post = True
UserAlertMonitorView.preview_edit._read_query_post = True
UserAlertMonitorView.preview_graph._read_query_post = True

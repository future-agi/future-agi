import math
import traceback
from copy import copy
from datetime import datetime, timedelta

import structlog
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Exists, Max, Min, OuterRef, Q
from django.http import Http404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers as drf_serializers
from rest_framework import status as drf_status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.utils.api_contracts import (
    ExplicitQueryAutoSchema,
    ManagementAPIAutoSchema,
    validated_request,
)
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.base_viewset import (
    BaseModelViewSetMixin,
    BaseModelViewSetMixinWithUserOrg,
    request_workspace_q,
)
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.tenant_scope import caller_organization
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.monitor import (
    MonitorMetricTypeChoices,
    ThresholdRuleChoices,
    UserAlertMonitor,
    UserAlertMonitorLog,
)
from tracer.models.project import Project
from tracer.permissions.metrics import MonitorWritePermission
from tracer.serializers.monitor import (
    UserAlertMonitorBulkMuteRequestSerializer,
    UserAlertMonitorBulkSelectionFilterSerializer,
    UserAlertMonitorCreateResponseSerializer,
    UserAlertMonitorDetailSerializer,
    UserAlertMonitorDuplicateDefinitionSerializer,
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
    UserAlertMonitorReadSerializer,
    UserAlertMonitorSerializer,
    UserAlertMonitorThresholdPreviewResponseSerializer,
)
from tracer.utils.helper import get_sort_query
from tracer.utils.monitor import (
    ANNOTATION_SCORE_OUTPUT_TYPES,
    MonitorConfigError,
    categorical_label_options,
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


def _apply_monitor_list_filters(
    queryset, *, search_text, project_ids, status_filters, metric_types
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

logger = structlog.get_logger(__name__)


def _parse_page_params(query_params, default_size: int = 30) -> tuple[int, int]:
    """Parse pagination params, clamped to sane bounds.

    A negative page_number reaches the queryset slice as a Django ValueError
    ("negative indexing"), which callers mislabel as a parse error or a 500.
    Raises ValueError for non-integer input.
    """
    page_number = int(query_params.get("page_number", 0))
    page_size = int(query_params.get("page_size", default_size))
    return max(page_number, 0), max(page_size, 1)


class _MonitorReadAutoSchema(ManagementAPIAutoSchema):
    """Document monitor responses without write-only delivery credentials."""

    def get_default_response_serializer(self):
        default = super().get_default_response_serializer()
        candidate = getattr(default, "child", default)
        if type(candidate) is UserAlertMonitorSerializer or candidate is UserAlertMonitorSerializer:
            return UserAlertMonitorReadSerializer(many=getattr(default, "many", False))
        return default


class UserAlertMonitorView(BaseModelViewSetMixinWithUserOrg, ModelViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated, MonitorWritePermission]
    serializer_class = UserAlertMonitorSerializer
    swagger_schema = _MonitorReadAutoSchema

    def _current_organization(self):
        # Returns None for unauthenticated requests (e.g. drf-yasg's fake view
        # during OpenAPI generation) instead of raising on AnonymousUser, which
        # would otherwise silently drop request bodies from the generated schema.
        # Otherwise the organization authentication resolved for the caller,
        # None included (a member removed from every organization): the
        # account's legacy organization field is not a second source.
        request = getattr(self, "request", None)
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return None
        return caller_organization(request)

    def _workspace_scope_q(self, field_name="workspace"):
        # The central rule includes authenticated-empty refusal before the
        # membership fallback; keep that refusal on this direct selector too.
        return request_workspace_q(self.request, field_name)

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

    # get_serializer is DRF's own: UserAlertMonitorSerializer limits ``project``
    # to the caller's observe projects (organization and workspace) when it is
    # built with the request, which get_serializer always passes.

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
        query_Set = _apply_monitor_list_filters(
            query_Set,
            search_text=search_text,
            project_ids=self.request.query_params.getlist("project_id"),
            status_filters=self.request.query_params.getlist("status"),
            metric_types=self.request.query_params.getlist("metric_type"),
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
                user_alert_object.useralertmonitorlog_set.select_related("resolved_by")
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
        # Resolve tenant scope before reading the body; let DRF return the
        # same 404 for a missing monitor and one outside this workspace.
        instance = self.get_object()
        try:
            data = self._scope_safe_update_data(request, instance, partial=partial)

            serializer = self.get_serializer(instance, data=data, partial=partial)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            updated_instance = serializer.save()
            updated_instance.logs.append(
                {
                    "timestamp": datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    "message": f"Monitor {updated_instance.name} has been updated",
                    "type": "INFO",
                }
            )
            updated_instance.save(update_fields=["logs"])
            return self._gm.success_response(serializer.data)
        except Exception as e:
            traceback.print_exc()
            logger.info(f"Error occurred while updating Alert Monitor: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_UPDATE_ALERT"))

    def _get_trend_data(self, monitor_obj, step=timedelta(days=1)):
        """
        Calculates trend data for a monitor using a dynamic time step.

        This function fetches all relevant log timestamps and performs bucketing
        in Python. This approach is conceptually simple and flexible.

        Args:
            monitor_obj: The UserAlertMonitor instance.
            step: A timedelta object for the interval (e.g., timedelta(days=2)).
        """
        end_date = timezone.now()
        start_date = end_date - timedelta(days=7)

        timestamps = monitor_obj.useralertmonitorlog_set.filter(
            created_at__gte=start_date,
            deleted=False,
        ).values_list("created_at", flat=True)

        num_buckets = int(math.ceil((end_date - start_date) / step))

        if num_buckets <= 0:
            return []

        buckets = [0] * num_buckets

        for ts in timestamps:
            if start_date <= ts < end_date:
                time_since_start = ts - start_date
                bucket_index = int(
                    time_since_start.total_seconds() // step.total_seconds()
                )
                if 0 <= bucket_index < num_buckets:
                    buckets[bucket_index] += 1

        trend_data = []
        for i in range(num_buckets):
            bucket_start_time = start_date + (i * step)
            midpoint = bucket_start_time + (step / 2)
            trend_data.append({"timestamp": midpoint.isoformat(), "count": buckets[i]})

        return trend_data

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
            updated_count = (
                super()
                .get_queryset()
                .filter(id__in=matching_ids)
                .update(is_mute=is_mute)
            )

            action_str = "muted" if is_mute else "unmuted"
            return self._gm.success_response(
                {
                    "message": f"{updated_count} User Alerts have been {action_str} successfully."
                }
            )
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
        try:
            queryset, total_records = self.get_queryset()
            queryset = queryset.prefetch_related("useralertmonitorlog_set")
            serializer = self.get_serializer(queryset, many=True)
            monitors = serializer.data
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

            for monitor_obj, monitor_dict in zip(queryset, monitors, strict=False):
                trend_data = self._get_trend_data(monitor_obj)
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
                    # Presence only; delivery credentials are write-only.
                    "pagerduty_configured": monitor_dict["pagerduty_configured"],
                    "slack_configured": monitor_dict["slack_configured"],
                    "webhook_configured": monitor_dict["webhook_configured"],
                    "threshold_type": monitor_obj.threshold_type,
                    "threshold_rule": monitor_obj.threshold_rule,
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

    def _enforce_monitor_create_quota(self, org):
        """The one organization-scoped gate for every monitor-creating write
        (create and both duplicate modes). Raises FeatureUnavailable (402)."""
        from tfc import ee_gating

        current_count = UserAlertMonitor.objects.filter(
            organization=org, deleted=False
        ).count()
        ee_gating.check_ee_can_create(
            ee_gating.EEResource.MONITORS,
            org_id=str(org.id),
            current_count=current_count,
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
        org = self._current_organization()
        if org is None:
            # A caller with no organization has no project to watch.
            return self._gm.not_found(get_error_message("PROJECT_NOT_FOUND"))
        self._enforce_monitor_create_quota(org)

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
                            "timestamp": datetime.now().strftime(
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
        except Exception as e:
            return self._gm.internal_server_error_response(str(e))

    @swagger_auto_schema(request_body=UserAlertMonitorSerializer, runtime_request_validation=True)
    def update(self, request, *args, **kwargs):
        return self._update_monitor(request, partial=False)

    @swagger_auto_schema(request_body=UserAlertMonitorSerializer, runtime_request_validation=True)
    def partial_update(self, request, *args, **kwargs):
        return self._update_monitor(request, partial=True)

    @validated_request(
        request_serializer=UserAlertMonitorDuplicateSerializer,
        responses={
            200: UserAlertMonitorDuplicateResponseSerializer,
            400: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
            500: ApiErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="duplicate")
    def duplicate(self, request, *args, **kwargs):
        data = request.validated_data
        org = self._current_organization()
        try:
            monitor = self._base_monitor_queryset().get(
                id=data["id"],
            )
        except UserAlertMonitor.DoesNotExist:
            return self._gm.not_found(get_error_message("MONITOR_NOT_FOUND"))
        self._enforce_monitor_create_quota(org)

        new_name = data["name"]
        if "definition" in data:
            serializer = UserAlertMonitorDuplicateDefinitionSerializer(
                data=data["definition"], context=self.get_serializer_context()
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            if serializer.validated_data["name"] != new_name:
                return self._gm.bad_request({"name": "Must match the definition name."})
            # Only credentials are inherited in fresh-definition mode. Do not
            # serialize the source (reads intentionally exclude its secrets),
            # and never persist an active copy before validating all form edits.
            credentials = {
                field: getattr(monitor, field)
                for field in (
                    "slack_webhook_url", "webhook_url", "pagerduty_routing_key"
                )
                if field not in serializer.validated_data
            }
            with transaction.atomic():
                duplicated_monitor = serializer.save(
                    **credentials,
                    workspace=serializer.validated_data["project"].workspace,
                    created_by=request.user,
                    threshold_rule=ThresholdRuleChoices.CURRENT.value,
                    logs=[{
                        "timestamp": datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        "message": f"Monitor {new_name} has been duplicated from {monitor.name}",
                        "type": "INFO",
                    }],
                )
            return self._gm.success_response({
                "id": str(duplicated_monitor.id),
                "message": f"{duplicated_monitor.name} duplicated successfully",
            })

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
            # The copy carries the same saved numbers, judged the same way.
            threshold_rule=monitor.threshold_rule,
            notification_emails=monitor.notification_emails,
            slack_webhook_url=monitor.slack_webhook_url,
            slack_notes=monitor.slack_notes,
            webhook_url=monitor.webhook_url,
            pagerduty_routing_key=monitor.pagerduty_routing_key,
            dynatrace_environment_url=monitor.dynatrace_environment_url,
            dynatrace_api_token=monitor.dynatrace_api_token,
            is_mute=False,
            filters=monitor.filters,
            logs=[
                {
                    "timestamp": datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    "message": f"Monitor {new_name} has been duplicated from {monitor.name}",
                    "type": "INFO",
                }
            ],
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
            org = self._current_organization()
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
                not in (
                    MonitorMetricTypeChoices.EVALUATION_METRICS.value,
                    MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
                    MonitorMetricTypeChoices.DERIVED_METRIC.value,
                )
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

            # Feedback labels of this project with a value to alert on (a text
            # label has none). A categorical label lists its options.
            score_options = []
            for score_label in AnnotationsLabels.no_workspace_objects.filter(
                project=project,
                organization_id=project.organization_id,
                type__in=list(ANNOTATION_SCORE_OUTPUT_TYPES),
            ).order_by("name"):
                option = {
                    "id": str(score_label.id),
                    "name": score_label.name,
                    "metric_type": MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
                    "output_type": score_label.type,
                }
                if score_label.type == "categorical":
                    option["choices"] = categorical_label_options(score_label)
                score_options.append(option)

            return self._gm.success_response(
                system_options + eval_options + score_options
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
                    data = self._scope_safe_update_data(request, instance, partial=False)
                else:
                    data = request.data.copy()
                    data["organization"] = self._current_organization().id
                    data.pop("workspace", None)
                    if getattr(request, "workspace", None):
                        data["workspace"] = request.workspace.id
                    data["created_by"] = request.user.id
                serializer = self.get_serializer(instance, data=data)
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)
                # Model defaults match creation; serializer defaults/validation
                # match save. No model save, alert log or notification runs.
                monitor = copy(instance) if instance is not None else UserAlertMonitor()
                # Mirror serializer.update's rule transition without saving.
                # Non-threshold edits retain an earlier saved rule.
                if (
                    instance is not None
                    and instance.threshold_rule == ThresholdRuleChoices.EARLIER
                    and serializer._changes_a_threshold(instance, serializer.validated_data)
                ):
                    monitor.threshold_rule = ThresholdRuleChoices.CURRENT.value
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
        except Exception:
            logger.warning("monitor_threshold_preview_failed")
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
            data = request.data.copy()
            # The action requires an authenticated caller, so the organization
            # is the one authentication resolved, as for the other actions. No
            # organization: the serializer rejects the body (no project is the
            # caller's), as it rejects an unknown project.
            organization = caller_organization(request)
            data["organization"] = organization.id if organization else None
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

            graph_data = get_graph_data(
                monitor=monitor,
                time_window_start=start_time,
                time_window_end=end_time,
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
            graph_data = get_graph_data(
                monitor=monitor,
                time_window_start=start_time,
                time_window_end=end_time,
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
    # A log row's organization is its alert monitor's.
    organization_lookup = "alert__organization"

    def _current_organization(self):
        # The organization authentication resolved for the caller, None
        # included (a member removed from every organization): the account's
        # legacy organization field is not a second source. A log has no
        # organization of its own, only its alert's, so every queryset below
        # depends on this value.
        return caller_organization(getattr(self, "request", None))

    # A log row has no workspace of its own, so the mixin cannot narrow it;
    # these apply the mixins' rule through the log's alert monitor, including
    # authenticated-empty refusal and the independent organization constraint.
    def _workspace_scope_q(self):
        return request_workspace_q(self.request, "alert__workspace")

    def _alert_workspace_scope_q(self):
        return request_workspace_q(self.request, "workspace")

    def _visible_alert_queryset(self):
        organization = self._current_organization()
        if organization is None:
            # No organization: no alert is the caller's.
            return UserAlertMonitor.objects.none()
        return UserAlertMonitor.objects.filter(
            self._alert_workspace_scope_q(),
            organization=organization,
            deleted=False,
        )

    def get_serializer_class(self):
        if self.action in {"create", "update", "partial_update"}:
            return UserAlertMonitorLogWriteSerializer
        return super().get_serializer_class()

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        serializer_obj = getattr(serializer, "child", serializer)
        fields = getattr(serializer_obj, "fields", None)
        if fields and "alert" in fields:
            fields["alert"].queryset = self._visible_alert_queryset()
        return serializer

    def get_queryset(self):
        queryset = super().get_queryset().select_related("resolved_by", "alert")
        organization = self._current_organization()
        if organization is None:
            # No organization: no log is the caller's.
            return queryset.none()
        return queryset.filter(
            self._workspace_scope_q(),
            alert__organization=organization,
        )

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
            queryset = self.get_queryset()
            serializer = self.get_serializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            return self._gm.bad_request(f"Error listing all logs: {str(e)}")

    @action(detail=True, methods=["get"], url_path="list")
    def list_for_alert(self, request, pk=None):
        try:
            queryset = self.get_queryset().filter(alert_id=pk)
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
                resolved=True, resolved_at=datetime.now(), resolved_by=request.user
            )

            return self._gm.success_response(
                f"{updated_count} log entries marked as resolved successfully"
            )
        except Exception as e:
            return self._gm.bad_request(f"Error resolving logs: {str(e)}")

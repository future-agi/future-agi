import uuid

import structlog
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.utils import get_request_organization
from agentcc.permissions import RefusesSupportWritesMixin
from integrations.permissions import INTEGRATION_ADMIN_MESSAGE, can_manage_integrations
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.serializers.export_schedule import (
    ExportConnectionResultSerializer,
    ExportConnectionTestSerializer,
    ExportScheduleListQuerySerializer,
    ExportScheduleListSerializer,
    ExportSchedulePatchSerializer,
    ExportScheduleReadSerializer,
    ExportScheduleWriteSerializer,
    destination_type,
)
from tracer.services.bulk_export_topic import (
    EXPORT_TOPIC_MAX_IDS,
    TopicFilterUnavailable,
    effective_window,
    resolve_topic_filter,
)
from tracer.utils.workspace_scope import project_queryset_for_request

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = dict.fromkeys((400, 401, 403, 404), ApiErrorResponseSerializer)


def _scoped_schedules(request):
    """The schedules the caller may read, each with its newest attempt."""
    attempts = BulkExportJob.objects.filter(schedule=OuterRef("pk")).order_by(
        "-created_at"
    )
    return ExportSchedule.objects.filter(
        project__in=project_queryset_for_request(request)
    ).annotate(
        last_status=Subquery(attempts.values("status")[:1]),
        last_error=Subquery(attempts.values("error")[:1]),
    )


def _is_integration_admin(request):
    return can_manage_integrations(
        request.user,
        get_request_organization(request),
        getattr(request, "workspace", None),
    )


def _require_integration_admin(request):
    """Defence in depth behind CanManageExportSchedules: writes need an
    organization Owner or Admin, or an Admin of the workspace."""
    if not _is_integration_admin(request):
        raise PermissionDenied(INTEGRATION_ADMIN_MESSAGE)


class CanManageExportSchedules(BasePermission):
    """Reads stay open to every member. Creating, changing, removing or testing
    a scheduled export needs an organization Owner or Admin, or an Admin of the
    workspace. DRF checks permissions before the view's request body is
    validated, so a refused role gets a 403, never a 400 that depends on the
    project's fields or the destination, and no validator runs for it."""

    message = INTEGRATION_ADMIN_MESSAGE

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        schedule_id = view.kwargs.get("schedule_id")
        if (
            schedule_id is not None
            and not _scoped_schedules(request).filter(pk=schedule_id).exists()
        ):
            # Not found before the role or the body is checked, so neither a
            # 403 nor a 400 tells a caller that a schedule exists outside its scope.
            raise Http404
        if schedule_id is None and request.method == "POST":
            # Create and connection test name a project in the body. One out of
            # scope is not found before the body is validated, so validation
            # errors cannot reveal that project's export columns.
            project_id = (
                request.data.get("project_id") if hasattr(request.data, "get") else None
            )
            if project_id:
                try:
                    uuid.UUID(str(project_id))
                except ValueError:
                    pass  # left to the serializer
                else:
                    if (
                        not project_queryset_for_request(request)
                        .filter(pk=project_id)
                        .exists()
                    ):
                        raise Http404
        return _is_integration_admin(request)


def _audit_change(request, schedule, change, changed_fields=None):
    """One audit row per change, written in the change's transaction so a failed
    write undoes the change (``log_audit`` logs and swallows a failure). It
    records the kind of change, the destination type, whether the schedule is
    enabled, its cadence and, for an update, the sorted names of the fields the
    request set; never a URL, host, bucket, credential, header or field value."""
    metadata = {
        "change": change,
        "destination_type": destination_type(schedule.destination),
        "enabled": schedule.enabled,
        "cadence": schedule.interval,
    }
    if changed_fields is not None:
        metadata["changed_fields"] = sorted(changed_fields)
    AuditLog.objects.create(
        organization_id=schedule.project.organization_id,
        actor=request.user,
        action=AuditAction.EXPORT_SCHEDULE_CHANGED,
        scope=AuditScope.WORKSPACE,
        target_id=schedule.id,
        metadata=metadata,
    )


def _validate_schedule_topic(request, project_id, row_type, filters) -> None:
    raw_topic = (filters or {}).get("topic")
    topic = (
        raw_topic.strip() if isinstance(raw_topic, str) and raw_topic.strip() else None
    )
    if not topic or row_type not in EXPORT_TOPIC_MAX_IDS:
        return
    try:
        resolve_topic_filter(
            request,
            str(project_id),
            topic,
            effective_window((filters or {}).get("filters") or []),
            EXPORT_TOPIC_MAX_IDS[row_type],
        )
    except TopicFilterUnavailable as exc:
        raise ValidationError(
            {"filters": ["This topic is not available for export."]},
            code="topic_unavailable",
        ) from exc


class ExportScheduleListView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated, CanManageExportSchedules]

    @validated_request(
        query_serializer=ExportScheduleListQuerySerializer,
        responses={200: ExportScheduleListSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        project = get_object_or_404(
            project_queryset_for_request(request),
            pk=request.validated_query_data["project_id"],
        )
        schedules = _scoped_schedules(request).filter(project=project)
        return Response(
            {"results": ExportScheduleReadSerializer(schedules, many=True).data}
        )

    @validated_request(
        request_serializer=ExportScheduleWriteSerializer,
        responses={201: ExportScheduleReadSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        _require_integration_admin(request)
        project = get_object_or_404(
            project_queryset_for_request(request),
            pk=request.validated_data["project_id"],
        )
        _validate_schedule_topic(
            request,
            project.pk,
            request.validated_data["row_type"],
            request.validated_data.get("filters"),
        )
        with transaction.atomic():
            schedule = request.validated_serializer.save(created_by=request.user)
            _audit_change(request, schedule, "created")
        return Response(ExportScheduleReadSerializer(schedule).data, status=201)


class ExportScheduleDetailView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated, CanManageExportSchedules]

    @validated_request(responses={200: ExportScheduleReadSerializer, **ERROR_RESPONSES})
    def get(self, request, schedule_id):
        schedule = get_object_or_404(_scoped_schedules(request), pk=schedule_id)
        return Response(ExportScheduleReadSerializer(schedule).data)

    @validated_request(
        request_serializer=ExportSchedulePatchSerializer,
        partial_request_validation=True,
        responses={200: ExportScheduleReadSerializer, **ERROR_RESPONSES},
    )
    def patch(self, request, schedule_id):
        _require_integration_admin(request)
        if "filters" in request.validated_data or "row_type" in request.validated_data:
            existing = get_object_or_404(_scoped_schedules(request), pk=schedule_id)
            _validate_schedule_topic(
                request,
                existing.project_id,
                request.validated_data.get("row_type", existing.row_type),
                request.validated_data.get("filters", existing.filters),
            )
        with transaction.atomic():
            schedule = get_object_or_404(
                _scoped_schedules(request).select_for_update(), pk=schedule_id
            )
            previous_principal_id = schedule.created_by_id
            # The admin who saves a change runs the schedule from now on, so it
            # keeps running after its creator leaves.
            if dict(request.validated_data) == {"enabled": False}:
                # Switching off checks no stored setting: a schedule whose view
                # or columns changed since must still be possible to stop.
                schedule.enabled = False
                schedule.created_by = request.user
                schedule.save(update_fields=["enabled", "created_by", "updated_at"])
            else:
                serializer = ExportScheduleWriteSerializer(
                    schedule, data=request.validated_data, partial=True
                )
                serializer.is_valid(raise_exception=True)
                serializer.save(created_by=request.user)
            changed_fields = list(request.validated_data.keys())
            if previous_principal_id != request.user.id:
                changed_fields.append("created_by")
            _audit_change(request, schedule, "updated", changed_fields=changed_fields)
        return Response(ExportScheduleReadSerializer(schedule).data)

    @validated_request(responses={204: None, **ERROR_RESPONSES})
    def delete(self, request, schedule_id):
        _require_integration_admin(request)
        with transaction.atomic():
            schedule = get_object_or_404(
                _scoped_schedules(request).select_for_update(), pk=schedule_id
            )
            _audit_change(request, schedule, "removed")
            schedule.delete()
        return Response(status=204)


class ExportConnectionTestThrottle(UserRateThrottle):
    """Each test makes outbound requests from a web worker."""

    scope = "export_connection_test"
    rate = "20/min"


class ExportScheduleConnectionTestView(RefusesSupportWritesMixin, APIView):
    """Check warehouse credentials before saving; returns only safe messages."""

    permission_classes = [IsAuthenticated, CanManageExportSchedules]
    throttle_classes = [ExportConnectionTestThrottle]

    @validated_request(
        request_serializer=ExportConnectionTestSerializer,
        responses={200: ExportConnectionResultSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        _require_integration_admin(request)
        from tracer.services.export_destination import (
            ExportConfigurationError,
            build_destination,
        )

        data = request.validated_data
        get_object_or_404(project_queryset_for_request(request), pk=data["project_id"])
        try:
            check = getattr(
                build_destination(data["destination"], data["credentials"]),
                "test_connection",
                None,
            )
            if check is None:
                return Response(
                    {
                        "ok": False,
                        "error": "Connection tests are available for BigQuery and Snowflake.",
                    },
                    status=status.HTTP_200_OK,
                )
            check()
        except ExportConfigurationError as exc:
            return Response(
                {"ok": False, "error": str(exc)},
                status=status.HTTP_200_OK,
            )
        except Exception as exc:  # noqa: BLE001 - sanitize vendor/client connection errors for caller
            # Vendor responses and client errors may quote credentials or data.
            logger.warning(
                "export_connection_test_failed", error_class=type(exc).__name__
            )
            return Response(
                {
                    "ok": False,
                    "error": "Could not connect to the destination. Check the settings and retry.",
                },
                status=status.HTTP_200_OK,
            )
        return Response({"ok": True, "error": None}, status=status.HTTP_200_OK)

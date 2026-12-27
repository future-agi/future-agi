"""Public, API-key management of a project's scheduled exports.

``GET /tracer/public/v1/projects/<project_id>/export-schedules/`` lists the
project's schedules and ``GET .../<schedule_id>/`` reads one with its recent
runs. ``POST .../<schedule_id>/pause/`` and ``.../resume/`` switch a schedule
off and on. Switching needs a full-scope key whose user may manage schedules in
the app (an organization Owner or Admin, or an Admin of the workspace). A switch
that changes the schedule writes the same audit row the app's change does; a
pause of a paused schedule, or a resume of a running one, changes nothing and,
unlike the app's ``PATCH``, writes no audit row.

Resume re-checks the stored settings as the app's ``PATCH {"enabled": true}``
does (the export query and the warehouse format rule), on a running schedule
too, and answers 400 with the app's message without enabling it. Untouched
stored export fields are not re-checked, because a column deleted since the
schedule was saved exports as empty. Pause checks nothing, as the app's
``PATCH {"enabled": false}``, so a schedule whose settings went stale can still
be stopped.

Pause and resume spend their own budget
(``TRACER_PUBLIC_EXPORT_SCHEDULE_WRITE_*_THROTTLE_RATE``), apart from the reads.

A schedule's destination is read only for its provider, bucket and prefix.
Credentials and every other destination field are never returned, and a run's
error text is never returned, only a fixed class. A schedule of another
project, or a missing one, answers 404 with one body.
"""

from __future__ import annotations

from django.db import transaction
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from integrations.permissions import INTEGRATION_ADMIN_MESSAGE
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.serializers.export_schedule import ExportScheduleWriteSerializer
from tracer.serializers.public_export_schedules import (
    RUN_HISTORY_LIMIT,
    PublicExportScheduleActionRequestSerializer,
    PublicExportScheduleDetailSerializer,
    PublicExportScheduleListQuerySerializer,
    PublicExportScheduleListSerializer,
    PublicExportScheduleSerializer,
    run_payload,
    schedule_payload,
)
from tracer.views.export_schedule import _audit_change, _is_integration_admin
from tracer.views.public_query import (
    PublicApiWriteScope,
    PublicQueryThrottle,
    _first_message,
    _project_before_validation,
    _PublicQueryView,
)

# Default budgets of pause and resume. Override with the environment variables
# (or Django settings) of the same name; a blank value keeps the default.
SWITCH_ORG_RATE_SETTING = "TRACER_PUBLIC_EXPORT_SCHEDULE_WRITE_ORG_THROTTLE_RATE"
SWITCH_KEY_RATE_SETTING = "TRACER_PUBLIC_EXPORT_SCHEDULE_WRITE_KEY_THROTTLE_RATE"
DEFAULT_SWITCH_ORG_RATE = "60/min"
DEFAULT_SWITCH_KEY_RATE = "30/min"
SWITCH_THROTTLE_SCOPE = "tracer_public_export_schedule_write"

_ERRORS = {
    400: ApiErrorResponseSerializer,
    401: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
}


def _last_status(schedule_id):
    return (
        BulkExportJob.objects.filter(schedule_id=schedule_id)
        .order_by("-created_at")
        .values_list("status", flat=True)
        .first()
    )


def _last_statuses(schedule_ids):
    """The newest run's status per schedule, in one query."""
    latest = {}
    rows = (
        BulkExportJob.objects.filter(schedule_id__in=schedule_ids)
        .order_by("schedule_id", "-created_at")
        .distinct("schedule_id")
        .values_list("schedule_id", "status")
    )
    for schedule_id, job_status in rows:
        latest[schedule_id] = job_status
    return latest


class PublicExportScheduleWriteThrottle(PublicQueryThrottle):
    """Pause and resume spend their own budget, apart from reads.

    Each switch locks the schedule row and may write an audit row, so the
    default is lower than the read budget: 30 a minute per key.
    """

    scope_name = SWITCH_THROTTLE_SCOPE
    org_rate = (SWITCH_ORG_RATE_SETTING, DEFAULT_SWITCH_ORG_RATE)
    key_rate = (SWITCH_KEY_RATE_SETTING, DEFAULT_SWITCH_KEY_RATE)


class _ScheduleView(_PublicQueryView):
    def _schedules(self, project):
        return ExportSchedule.objects.filter(project=project)


class PublicExportScheduleListView(_ScheduleView):
    """``GET /tracer/public/v1/projects/<project_id>/export-schedules/``."""

    @_project_before_validation
    @validated_request(
        query_serializer=PublicExportScheduleListQuerySerializer,
        responses={200: PublicExportScheduleListSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_export_schedules_list",
        operation_summary="List a project's scheduled exports",
        operation_description=(
            "Lists the project's scheduled exports, newest first, with the "
            "destination's provider, bucket and prefix only. Credentials are "
            "never returned. `next_run_at` is null for a paused schedule."
        ),
    )
    def get(self, request, project_id):
        schedules = list(self._schedules(request.public_project))
        statuses = _last_statuses([item.id for item in schedules])
        return Response(
            {
                "results": [
                    schedule_payload(item, statuses.get(item.id)) for item in schedules
                ]
            }
        )


class PublicExportScheduleDetailView(_ScheduleView):
    """``GET /tracer/public/v1/projects/<project_id>/export-schedules/<id>/``."""

    @_project_before_validation
    @validated_request(
        responses={200: PublicExportScheduleDetailSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_export_schedules_read",
        operation_summary="Read a scheduled export with its recent runs",
        operation_description=(
            f"Reads one scheduled export with its last {RUN_HISTORY_LIMIT} runs, "
            "newest first. A run's `error_class` is one of `timeout`, "
            "`queue_expired` or `failed`; error text is never returned."
        ),
    )
    def get(self, request, project_id, schedule_id):
        schedule = (
            self._schedules(request.public_project).filter(pk=schedule_id).first()
        )
        if schedule is None:
            return self._not_found("Export schedule")
        jobs = list(
            BulkExportJob.objects.filter(schedule=schedule).order_by("-created_at")[
                :RUN_HISTORY_LIMIT
            ]
        )
        body = schedule_payload(schedule, jobs[0].status if jobs else None)
        body["runs"] = [run_payload(job) for job in jobs]
        return Response(body)


class _ScheduleSwitchView(_ScheduleView):
    """Pause or resume one schedule.

    A no-op switch answers 200 and writes no audit row, unlike the app's
    ``PATCH``, which writes one for every change it accepts. Resume runs the
    app's validation of the stored settings (query and warehouse format,
    without re-checking untouched stored export fields), on a running schedule
    too; pause runs none, so a broken schedule can always be stopped.
    """

    permission_classes = [IsAuthenticated, PublicApiWriteScope]
    throttle_classes = [PublicExportScheduleWriteThrottle]
    enable: bool = True

    def _switch(self, request, project_id, schedule_id):
        project = request.public_project
        # Not found before the role is checked, so a 403 never tells a caller
        # that a schedule exists outside its project.
        if not self._schedules(project).filter(pk=schedule_id).exists():
            return self._not_found("Export schedule")
        if not _is_integration_admin(request):
            raise PermissionDenied(INTEGRATION_ADMIN_MESSAGE)
        with transaction.atomic():
            schedule = (
                self._schedules(project).select_for_update().filter(pk=schedule_id)
            ).first()
            if schedule is None:
                return self._not_found("Export schedule")
            if self.enable:
                # What the app's PATCH {"enabled": true} checks; never saved.
                check = ExportScheduleWriteSerializer(
                    schedule, data={"enabled": True}, partial=True
                )
                if not check.is_valid():
                    return self._gm.custom_error_response(
                        status.HTTP_400_BAD_REQUEST,
                        _first_message(check.errors),
                        code="invalid",
                    )
            if schedule.enabled != self.enable:
                schedule.enabled = self.enable
                schedule.save(update_fields=["enabled", "updated_at"])
                _audit_change(request, schedule, "updated", changed_fields=["enabled"])
        return Response(
            schedule_payload(schedule, _last_status(schedule.id)),
            status=status.HTTP_200_OK,
        )


class PublicExportSchedulePauseView(_ScheduleSwitchView):
    """``POST .../export-schedules/<id>/pause/``."""

    enable = False

    @_project_before_validation
    @validated_request(
        request_serializer=PublicExportScheduleActionRequestSerializer,
        responses={200: PublicExportScheduleSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_export_schedules_pause",
        operation_summary="Pause a scheduled export",
        operation_description=(
            "Switches the schedule off. Pausing a paused schedule answers 200 "
            "unchanged. The stored settings are not checked, so a schedule "
            "the app would refuse to change can still be paused. Needs a full "
            "key whose user may manage scheduled exports in the app; any "
            "other answers 403."
        ),
    )
    def post(self, request, project_id, schedule_id):
        return self._switch(request, project_id, schedule_id)


class PublicExportScheduleResumeView(_ScheduleSwitchView):
    """``POST .../export-schedules/<id>/resume/``."""

    enable = True

    @_project_before_validation
    @validated_request(
        request_serializer=PublicExportScheduleActionRequestSerializer,
        responses={200: PublicExportScheduleSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_export_schedules_resume",
        operation_summary="Resume a scheduled export",
        operation_description=(
            "Switches the schedule on; `next_run_at` says when its next run is "
            "due. The stored settings are checked as the "
            "app checks them; settings it would refuse answer 400 and the "
            "schedule stays as it was. Resuming a running schedule with valid "
            "settings answers 200 unchanged. Needs a full key whose user may "
            "manage scheduled exports in the app; any other answers 403."
        ),
    )
    def post(self, request, project_id, schedule_id):
        return self._switch(request, project_id, schedule_id)

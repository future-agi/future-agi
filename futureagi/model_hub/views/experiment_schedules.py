from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.experiment_schedules import ExperimentSchedule
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.experiment_schedules import (
    ExperimentScheduleResponseSerializer,
    ExperimentScheduleWriteSerializer,
)
from model_hub.services import experiment_schedules as schedules
from model_hub.utils.workspace_scope import request_workspace
from model_hub.views.experiments import _scoped_experiment_queryset
from tfc.constants.roles import RolePermissions
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods
from tracer.models.monitor import mask_delivery_credential


def _iso(value):
    return value.isoformat() if value else None


def _default_timezone(user):
    name = getattr(user, "last_timezone", None)
    return name if name and schedules.valid_timezone(name) else "UTC"


def _is_admin(request):
    workspace = request_workspace(request)
    role = request.user.get_workspace_role(workspace) if workspace else None
    return role in RolePermissions.ADMIN_ROLES


def _payload(schedule, user, *, include_webhook=True):
    if schedule is None or schedule.frequency not in schedules.FREQUENCIES:
        return {
            "frequency": "off",
            "time": "09:00",
            "weekday": 0,
            "timezone": _default_timezone(user),
            "threshold": 0,
            "notification_emails": [],
            "webhook_url": None,
            "next_run_at": None,
            "last_run_at": _iso(schedule.last_run_at) if schedule else None,
        }
    clock = schedules._clock(schedule.time).strftime("%H:%M")
    webhook = (
        schedule.webhook_url
        if include_webhook
        else (
            mask_delivery_credential(schedule.webhook_url)
            if schedule.webhook_url
            else None
        )
    )
    return {
        "frequency": schedule.frequency,
        "time": clock,
        "weekday": schedule.weekday,
        "timezone": schedule.timezone,
        "threshold": schedule.threshold,
        "notification_emails": list(schedule.notification_emails or []),
        "webhook_url": webhook,
        # No next run while the tick would skip it (schedule_refusal).
        "next_run_at": None
        if schedules.schedule_refusal(schedule.experiment)
        else _iso(
            schedules.next_run_at(
                schedule.frequency,
                clock,
                schedule.weekday,
                schedule.timezone,
                timezone.now(),
            )
        ),
        "last_run_at": _iso(schedule.last_run_at),
    }


def _save_schedule(experiment, user, data):
    fields = {
        "frequency": data["frequency"],
        "time": data["time"],
        "weekday": data["weekday"],
        "timezone": data["timezone"] or _default_timezone(user),
        "threshold": data["threshold"],
        "notification_emails": data["notification_emails"],
        "webhook_url": data["webhook_url"],
    }
    timetable = ("frequency", "time", "weekday", "timezone")
    for attempt in range(2):
        try:
            with transaction.atomic():
                schedule = (
                    ExperimentSchedule.no_workspace_objects.select_for_update()
                    .filter(experiment=experiment)
                    .first()
                )
                changed = schedule is None or any(
                    str(getattr(schedule, key))[: 5 if key == "time" else None]
                    != str(fields[key])
                    for key in timetable
                )
                if schedule is None:
                    schedule = ExperimentSchedule(experiment=experiment)
                for key, value in fields.items():
                    setattr(schedule, key, value)
                if changed:
                    # Slots already past when the timetable is saved are not replayed.
                    schedule.last_slot_at = schedules.latest_slot(
                        fields["frequency"],
                        fields["time"],
                        fields["weekday"],
                        fields["timezone"],
                        timezone.now(),
                    )
                schedule.save()
                schedule.refresh_from_db()
                return schedule
        except IntegrityError:
            if attempt == 1:
                raise
    raise AssertionError("unreachable")


class ExperimentScheduleView(APIView):
    """Read, update, or clear an experiment's schedule configuration."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _experiment(self, request, experiment_id):
        return (
            _scoped_experiment_queryset(request)
            .filter(pk=experiment_id, dataset__deleted=False)
            .first()
        )

    @validated_request(
        responses={
            200: ExperimentScheduleResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        operation_id="experiment_schedule_read",
        operation_description=(
            "Read the experiment's saved schedule configuration. An experiment "
            "with no saved schedule reads as frequency off. Non-admin members "
            "receive a masked webhook_url. Automated run dispatch and alerts "
            "are not triggered by this CRUD endpoint and require the schedule "
            "dispatcher worker. An experiment outside the caller's "
            "organization or workspace returns 404."
        ),
    )
    def get(self, request, experiment_id):
        experiment = self._experiment(request, experiment_id)
        if experiment is None:
            return self._gm.not_found("Experiment not found")
        schedule = ExperimentSchedule.no_workspace_objects.filter(
            experiment=experiment
        ).first()
        return self._gm.success_response(
            _payload(schedule, request.user, include_webhook=_is_admin(request))
        )

    @validated_request(
        request_serializer=ExperimentScheduleWriteSerializer,
        responses={
            200: ExperimentScheduleResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="experiment_schedule_write",
        operation_description=(
            "Create or replace the experiment's saved schedule configuration "
            "(timetable, threshold, emails, and https webhook URL). Setting "
            "frequency to off clears the saved schedule. Saving configuration "
            "does not start scheduled runs or deliver alerts on its own; "
            "execution and alerting follow in the schedule dispatcher. "
            "Requires a workspace Owner, Admin, or workspace admin."
        ),
    )
    def put(self, request, experiment_id):
        experiment = self._experiment(request, experiment_id)
        if experiment is None:
            return self._gm.not_found("Experiment not found")
        if not _is_admin(request):
            return self._gm.forbidden_response(
                "Only a workspace admin can change a schedule."
            )
        data = request.validated_data
        if data["frequency"] == "off":
            ExperimentSchedule.no_workspace_objects.filter(
                experiment=experiment
            ).delete()
            return self._gm.success_response(
                _payload(None, request.user, include_webhook=True)
            )
        refusal = schedules.schedule_refusal(
            experiment,
            alerts=bool(data["notification_emails"] or data["webhook_url"]),
        )
        if refusal:
            return self._gm.bad_request(refusal)
        schedule = _save_schedule(experiment, request.user, data)
        return self._gm.success_response(
            _payload(schedule, request.user, include_webhook=True)
        )

    @validated_request(
        responses={
            200: ExperimentScheduleResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        operation_id="experiment_schedule_delete",
        operation_description=(
            "Clear the experiment's saved schedule configuration and reset "
            "frequency to off. Requires a workspace Owner, Admin, or "
            "workspace admin. An experiment outside the caller's organization "
            "or workspace returns 404."
        ),
    )
    def delete(self, request, experiment_id):
        experiment = self._experiment(request, experiment_id)
        if experiment is None:
            return self._gm.not_found("Experiment not found")
        if not _is_admin(request):
            return self._gm.forbidden_response(
                "Only a workspace admin can change a schedule."
            )
        ExperimentSchedule.no_workspace_objects.filter(experiment=experiment).delete()
        return self._gm.success_response(
            _payload(None, request.user, include_webhook=True)
        )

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


def _iso(value):
    return value.isoformat() if value else None


def _default_timezone(user):
    name = getattr(user, "last_timezone", None)
    return name if name and schedules.valid_timezone(name) else "UTC"


def _payload(schedule, user):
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
    return {
        "frequency": schedule.frequency,
        "time": clock,
        "weekday": schedule.weekday,
        "timezone": schedule.timezone,
        "threshold": schedule.threshold,
        "notification_emails": list(schedule.notification_emails or []),
        "webhook_url": schedule.webhook_url,
        "next_run_at": _iso(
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


class ExperimentScheduleView(APIView):
    """Read or replace the timetable that re-runs an experiment."""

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
            "Read the experiment's schedule: how often it re-runs, when next, "
            "and where regression alerts go. An experiment with no schedule "
            "reads as frequency off. An experiment outside the caller's "
            "organization or workspace is a 404."
        ),
    )
    def get(self, request, experiment_id):
        experiment = self._experiment(request, experiment_id)
        if experiment is None:
            return self._gm.not_found("Experiment not found")
        schedule = ExperimentSchedule.no_workspace_objects.filter(
            experiment=experiment
        ).first()
        return self._gm.success_response(_payload(schedule, request.user))

    @validated_request(
        request_serializer=ExperimentScheduleWriteSerializer,
        responses={
            200: ExperimentScheduleResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="experiment_schedule_write",
        operation_description=(
            "Replace the experiment's schedule. frequency off clears it. When "
            "due, one new run starts against the newest saved dataset version, "
            "and a finished run with more regressed cases than threshold versus "
            "the baseline alerts the listed emails and the https webhook once. "
            "Requires a workspace Owner, Admin or workspace admin."
        ),
    )
    def put(self, request, experiment_id):
        experiment = self._experiment(request, experiment_id)
        if experiment is None:
            return self._gm.not_found("Experiment not found")
        workspace = request_workspace(request)
        role = request.user.get_workspace_role(workspace) if workspace else None
        if role not in RolePermissions.ADMIN_ROLES:
            return self._gm.forbidden_response(
                "Only a workspace admin can change a schedule."
            )
        data = request.validated_data
        if data["frequency"] == "off":
            ExperimentSchedule.no_workspace_objects.filter(
                experiment=experiment
            ).delete()
            return self._gm.success_response(_payload(None, request.user))
        fields = {
            "frequency": data["frequency"],
            "time": data["time"],
            "weekday": data["weekday"],
            "timezone": data["timezone"] or _default_timezone(request.user),
            "threshold": data["threshold"],
            "notification_emails": data["notification_emails"],
            "webhook_url": data["webhook_url"],
        }
        timetable = ("frequency", "time", "weekday", "timezone")
        schedule = ExperimentSchedule.no_workspace_objects.filter(
            experiment=experiment
        ).first()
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
        return self._gm.success_response(_payload(schedule, request.user))

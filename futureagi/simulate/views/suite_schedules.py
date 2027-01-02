from uuid import UUID

from rest_framework import status, viewsets
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from accounts.permissions import RefusesSupportSession
from simulate.serializers.suite_schedules import (
    SuiteScheduleCreateSerializer,
    SuiteScheduleHistoryResponseSerializer,
    SuiteScheduleListResponseSerializer,
    SuiteScheduleSerializer,
    SuiteScheduleUpdateSerializer,
)
from simulate.services import suite_schedules as schedule_services
from simulate.services.hosted_harness import HostedHarnessError
from simulate.views.scoping import scoped_harness_environment
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import EmptyRequestSerializer


class SuiteScheduleViewSet(viewsets.ViewSet):
    """Daily or weekly runs of a named suite, their history and regression flags."""

    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def _not_found(self, message: str = "Environment not found") -> Response:
        return Response(
            build_error_envelope(message, status_code=status.HTTP_404_NOT_FOUND),
            status=status.HTTP_404_NOT_FOUND,
        )

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(
                exc.as_dict(), status=exc.status_code, headers=exc.headers()
            )
        return super().handle_exception(exc)

    def _schedule(self, request, environment_id, schedule_id):
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return None, self._not_found()
        try:
            parsed = UUID(str(schedule_id))
        except ValueError:
            return None, self._not_found("Schedule not found")
        schedule = schedule_services.get_schedule(
            environment=environment, schedule_id=parsed
        )
        if schedule is None:
            return None, self._not_found("Schedule not found")
        return schedule, None

    @validated_request(
        responses={200: SuiteScheduleListResponseSerializer},
        operation_id="simulate_api_harness-environments_suite_schedules_list",
    )
    def list(self, request, environment_id=None):
        """Every schedule of the environment's named suites."""
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        schedules = schedule_services.list_schedules(environment=environment)
        return Response(
            SuiteScheduleListResponseSerializer({"schedules": schedules}).data
        )

    @viewer_denied("create a schedule")
    @validated_request(
        request_serializer=SuiteScheduleCreateSerializer,
        responses={201: SuiteScheduleSerializer},
        request_methods=["POST"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_suite_schedules_create",
    )
    def create(self, request, environment_id=None):
        """Schedule a named suite daily or weekly, pinned to an environment version."""
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        data = request.validated_data
        schedule = schedule_services.create_schedule(
            environment=environment,
            named_suite_id=data["named_suite_id"],
            cadence=data["cadence"],
            hour_utc=data["hour_utc"],
            weekday=data.get("weekday"),
            environment_version_id=data.get("environment_version_id"),
            trials=data.get("trials", 1),
            regression_threshold_pts=data.get("regression_threshold_pts"),
            user=request.user,
        )
        return Response(
            SuiteScheduleSerializer(schedule).data, status=status.HTTP_201_CREATED
        )

    @validated_request(
        responses={200: SuiteScheduleSerializer},
        operation_id="simulate_api_harness-environments_suite_schedules_read",
    )
    def retrieve(self, request, environment_id=None, schedule_id=None):
        schedule, refusal = self._schedule(request, environment_id, schedule_id)
        if refusal is not None:
            return refusal
        return Response(SuiteScheduleSerializer(schedule).data)

    @viewer_denied("update a schedule")
    @validated_request(
        request_serializer=SuiteScheduleUpdateSerializer,
        responses={200: SuiteScheduleSerializer},
        request_methods=["PATCH"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_suite_schedules_partial_update",
    )
    def partial_update(self, request, environment_id=None, schedule_id=None):
        schedule, refusal = self._schedule(request, environment_id, schedule_id)
        if refusal is not None:
            return refusal
        updated = schedule_services.update_schedule(
            environment=schedule.environment,
            schedule_id=schedule.id,
            changes=dict(request.validated_data),
        )
        return Response(SuiteScheduleSerializer(updated).data)

    @viewer_denied("pause a schedule")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: SuiteScheduleSerializer},
        operation_id="simulate_api_harness-environments_suite_schedules_pause",
    )
    def pause(self, request, environment_id=None, schedule_id=None):
        return self._set_paused(request, environment_id, schedule_id, True)

    @viewer_denied("resume a schedule")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: SuiteScheduleSerializer},
        operation_id="simulate_api_harness-environments_suite_schedules_resume",
    )
    def resume(self, request, environment_id=None, schedule_id=None):
        return self._set_paused(request, environment_id, schedule_id, False)

    def _set_paused(self, request, environment_id, schedule_id, paused):
        schedule, refusal = self._schedule(request, environment_id, schedule_id)
        if refusal is not None:
            return refusal
        updated = schedule_services.set_paused(
            environment=schedule.environment, schedule_id=schedule.id, paused=paused
        )
        return Response(SuiteScheduleSerializer(updated).data)

    @viewer_denied("delete a schedule")
    @validated_request(
        responses={204: "Deleted"},
        operation_id="simulate_api_harness-environments_suite_schedules_delete",
    )
    def destroy(self, request, environment_id=None, schedule_id=None):
        schedule, refusal = self._schedule(request, environment_id, schedule_id)
        if refusal is not None:
            return refusal
        schedule_services.delete_schedule(
            environment=schedule.environment, schedule_id=schedule.id
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(
        responses={200: SuiteScheduleHistoryResponseSerializer},
        operation_id="simulate_api_harness-environments_suite_schedules_history",
    )
    def history(self, request, environment_id=None, schedule_id=None):
        """Each slot of the schedule, newest first: its run, status, pass rate and regression flag."""
        schedule, refusal = self._schedule(request, environment_id, schedule_id)
        if refusal is not None:
            return refusal
        runs = schedule_services.schedule_history(schedule)
        return Response(
            SuiteScheduleHistoryResponseSerializer(
                {"schedule": schedule, "runs": runs}
            ).data
        )


suite_schedule_collection = SuiteScheduleViewSet.as_view(
    {"get": "list", "post": "create"}
)
suite_schedule_detail = SuiteScheduleViewSet.as_view(
    {"get": "retrieve", "patch": "partial_update", "delete": "destroy"}
)
suite_schedule_pause = SuiteScheduleViewSet.as_view({"post": "pause"})
suite_schedule_resume = SuiteScheduleViewSet.as_view({"post": "resume"})
suite_schedule_history = SuiteScheduleViewSet.as_view({"get": "history"})

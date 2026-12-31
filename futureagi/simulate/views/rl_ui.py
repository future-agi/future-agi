"""Views for the RL training UI endpoints (support, scenarios, pass rules, attempts, logs, runs, held-out, compare)."""

from __future__ import annotations

from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from agentcc.permissions import RefusesSupportWritesMixin
from simulate.serializers.rl_ui import (
    RlUiAttemptDetailSerializer,
    RlUiAttemptListSerializer,
    RlUiAttemptLogSerializer,
    RlUiAttemptsQuerySerializer,
    RlUiCompareQuerySerializer,
    RlUiCompareSerializer,
    RlUiHeldOutListSerializer,
    RlUiHeldOutQuerySerializer,
    RlUiHeldOutSerializer,
    RlUiHeldOutStartRequestSerializer,
    RlUiLockListSerializer,
    RlUiPassRuleListSerializer,
    RlUiRunDetailSerializer,
    RlUiRunListSerializer,
    RlUiRunLogListSerializer,
    RlUiRunScopedQuerySerializer,
    RlUiRunsListQuerySerializer,
    RlUiRunsQuerySerializer,
    RlUiScenarioListSerializer,
    RlUiScenariosQuerySerializer,
    RlUiSupportSerializer,
    RlUiWorkspaceRunListSerializer,
    RlUiWorkspaceRunsDeleteRequestSerializer,
    RlUiWorkspaceRunsDeleteResponseSerializer,
    RlUiWorkspaceRunsQuerySerializer,
)
from simulate.services import rl_ui, rl_ui_runs
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.api_contracts import validated_request
from tfc.utils.errors import format_validation_error


class _RlUiView(RefusesSupportWritesMixin, APIView):
    """Signed-in user or user API key; trainer keys refused by default authentication."""

    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(exc.as_dict(), status=exc.status_code)
        return super().handle_exception(exc)

    @staticmethod
    def _target(request, environment_id=None, suite_release_id=None, require_lock=True):
        return rl_ui_runs.resolve_ui_target(
            request,
            environment_id=environment_id,
            suite_release_id=suite_release_id,
            require_lock=require_lock,
        )

    @staticmethod
    def _page_args(request) -> tuple[int, int]:
        return rl_ui_runs.parse_pagination(request)


def _held_out_refused(errors: dict) -> Response:
    unknown = any(problems == ["Unknown field."] for problems in errors.values())
    first_field = next(iter(errors))
    refused = HostedHarnessError(
        "unknown_field" if unknown else f"{first_field}_invalid",
        format_validation_error(errors),
    )
    return Response(refused.as_dict(), status=refused.status_code)


class RlUiSupportView(_RlUiView):
    """Training support, active lock summary, unserved scenarios, and held-out availability."""

    @validated_request(responses={200: RlUiSupportSerializer})
    def get(self, request, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.support(
                request,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiScenariosView(_RlUiView):
    """Per-scenario pass rates, last-20 outcomes, and most common failure."""

    @validated_request(
        query_serializer=RlUiScenariosQuerySerializer,
        responses={200: RlUiScenarioListSerializer},
    )
    def get(self, request, environment_id=None, suite_release_id=None):
        page, page_size = self._page_args(request)
        return Response(
            rl_ui.scenarios(
                request,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
                page=page,
                page_size=page_size,
            )
        )


class RlUiPassRulesView(_RlUiView):
    """Per-rule pass rates and common failure sentences across scored train attempts."""

    @validated_request(
        query_serializer=RlUiRunScopedQuerySerializer,
        responses={200: RlUiPassRuleListSerializer},
    )
    def get(self, request, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.pass_rules(
                request,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiAttemptsView(_RlUiView):
    """Paginated attempts list across outside-agent and hosted-agent runs."""

    @validated_request(
        query_serializer=RlUiAttemptsQuerySerializer,
        responses={200: RlUiAttemptListSerializer},
    )
    def get(self, request, environment_id=None, suite_release_id=None):
        page, page_size = self._page_args(request)
        return Response(
            rl_ui.attempts(
                request,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
                page=page,
                page_size=page_size,
            )
        )


class RlUiAttemptDetailView(_RlUiView):
    """Attempt detail, pass rules, failure sentences, and replay."""

    @validated_request(responses={200: RlUiAttemptDetailSerializer})
    def get(self, request, attempt_ref, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.attempt_detail(
                request,
                attempt_ref,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiAttemptLogView(_RlUiView):
    """Stored sandbox or call log for one attempt."""

    @validated_request(responses={200: RlUiAttemptLogSerializer})
    def get(self, request, attempt_ref, environment_id=None, suite_release_id=None):
        return Response(
            rl_ui.attempt_log(
                request,
                attempt_ref,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
            )
        )


class RlUiRunLogsView(_RlUiView):
    """Paginated list of attempts in a run that have a stored log."""

    @validated_request(
        query_serializer=RlUiRunsQuerySerializer,
        responses={200: RlUiRunLogListSerializer},
    )
    def get(self, request, run_ref, environment_id=None, suite_release_id=None):
        page, page_size = self._page_args(request)
        return Response(
            rl_ui.run_logs(
                request,
                run_ref,
                environment_id=environment_id,
                suite_release_id=suite_release_id,
                page=page,
                page_size=page_size,
            )
        )


class RlUiWorkspaceRunsView(_RlUiView):
    """Runs of every environment of the workspace, for the RL training page."""

    @validated_request(
        query_serializer=RlUiWorkspaceRunsQuerySerializer,
        responses={200: RlUiWorkspaceRunListSerializer},
    )
    def get(self, request):
        page, page_size = self._page_args(request)
        return Response(
            rl_ui_runs.list_workspace_runs(
                request,
                page=page,
                page_size=page_size,
                query=request.validated_query_data,
            )
        )


class RlUiWorkspaceRunsDeleteView(_RlUiView):
    @viewer_denied("delete training runs")
    @validated_request(
        request_serializer=RlUiWorkspaceRunsDeleteRequestSerializer,
        responses={200: RlUiWorkspaceRunsDeleteResponseSerializer},
        reject_unknown_fields=True,
    )
    def post(self, request):
        filters = dict(request.validated_data)
        return Response(
            rl_ui_runs.delete_workspace_runs(
                request,
                run_refs=filters.pop("run_refs"),
                select_all=filters.pop("select_all"),
                expected_count=filters.pop("expected_count", None),
                filters=filters,
            )
        )


class RlUiLocksView(_RlUiView):
    """Every lock an environment has had, active or not, newest first."""

    @validated_request(responses={200: RlUiLockListSerializer})
    def get(self, request, environment_id):
        return Response(rl_ui_runs.list_locks(request, environment_id))


class RlUiRunsView(_RlUiView):
    @validated_request(
        query_serializer=RlUiRunsListQuerySerializer,
        responses={200: RlUiRunListSerializer},
    )
    def get(self, request, environment_id=None, suite_release_id=None):
        # Past locks' runs stay readable after the environment is unlocked.
        target = self._target(
            request,
            environment_id=environment_id,
            suite_release_id=suite_release_id,
            require_lock=False,
        )
        page, page_size = self._page_args(request)
        return Response(
            rl_ui_runs.list_runs(
                request,
                target,
                lock_id=request.validated_query_data.get("lock"),
                page=page,
                page_size=page_size,
            )
        )


class RlUiRunDetailView(_RlUiView):
    @validated_request(responses={200: RlUiRunDetailSerializer})
    def get(self, request, run_ref, environment_id=None, suite_release_id=None):
        target = self._target(
            request,
            environment_id=environment_id,
            suite_release_id=suite_release_id,
            require_lock=False,
        )
        return Response(rl_ui_runs.get_run(request, target, run_ref))

    @viewer_denied("delete a training run")
    @swagger_auto_schema(responses={204: "Deleted"})
    def delete(self, request, run_ref, environment_id=None, suite_release_id=None):
        rl_ui.delete_run(
            request,
            run_ref,
            environment_id=environment_id,
            suite_release_id=suite_release_id,
        )
        return Response(status=204)


class RlUiHeldOutView(_RlUiView):
    @validated_request(
        query_serializer=RlUiHeldOutQuerySerializer,
        responses={200: RlUiHeldOutListSerializer},
    )
    def get(self, request, environment_id=None, suite_release_id=None):
        target = self._target(
            request, environment_id=environment_id, suite_release_id=suite_release_id
        )
        page, page_size = self._page_args(request)
        run_ref = request.query_params.get("run") or None
        return Response(
            rl_ui_runs.list_held_out(
                request, target, run_ref=run_ref, page=page, page_size=page_size
            )
        )

    @validated_request(
        RlUiHeldOutStartRequestSerializer,
        responses={201: RlUiHeldOutSerializer},
        reject_unknown_fields=True,
        validation_error_response=_held_out_refused,
    )
    def post(self, request, environment_id=None, suite_release_id=None):
        target = self._target(
            request, environment_id=environment_id, suite_release_id=suite_release_id
        )
        return Response(
            rl_ui_runs.start_held_out(request, target, request.validated_data),
            status=201,
        )


class RlUiHeldOutDetailView(_RlUiView):
    @validated_request(responses={200: RlUiHeldOutSerializer})
    def get(self, request, evaluation_id, environment_id=None, suite_release_id=None):
        target = self._target(
            request, environment_id=environment_id, suite_release_id=suite_release_id
        )
        return Response(rl_ui_runs.get_held_out(request, target, evaluation_id))


class RlUiCompareView(_RlUiView):
    @validated_request(
        query_serializer=RlUiCompareQuerySerializer,
        responses={200: RlUiCompareSerializer},
    )
    def get(self, request, environment_id=None, suite_release_id=None):
        # compare_runs asks for the active lock itself, unless ``lock`` names one.
        target = self._target(
            request,
            environment_id=environment_id,
            suite_release_id=suite_release_id,
            require_lock=False,
        )
        return Response(
            rl_ui_runs.compare_runs(
                request,
                target,
                runs_param=request.query_params.get("runs"),
                checkpoints_param=request.query_params.get("checkpoints"),
                run_param=request.query_params.get("run"),
                lock_id=request.validated_query_data.get("lock"),
            )
        )

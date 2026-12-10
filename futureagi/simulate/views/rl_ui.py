"""RL UI views for runs, run page, held-out evaluations, and compare."""

from __future__ import annotations

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.serializers.rl_ui import (
    RlUiCompareQuerySerializer,
    RlUiCompareSerializer,
    RlUiHeldOutListSerializer,
    RlUiHeldOutQuerySerializer,
    RlUiHeldOutSerializer,
    RlUiHeldOutStartRequestSerializer,
    RlUiRunDetailSerializer,
    RlUiRunListSerializer,
    RlUiRunsQuerySerializer,
)
from simulate.services import rl_ui_runs
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.api_contracts import validated_request
from tfc.utils.errors import format_validation_error


class _RlUiView(APIView):
    """Signed-in user or user API key; trainer keys refused by default authentication."""

    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(exc.as_dict(), status=exc.status_code)
        return super().handle_exception(exc)

    @staticmethod
    def _target(request, environment_id=None, suite_release_id=None):
        return rl_ui_runs.resolve_ui_target(
            request,
            environment_id=environment_id,
            suite_release_id=suite_release_id,
        )

    @staticmethod
    def _page_args(request) -> tuple[int, int]:
        try:
            page = int(request.query_params.get("page", 1))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = int(request.query_params.get("page_size", 50))
        except (TypeError, ValueError):
            page_size = 50
        return page, page_size


def _held_out_refused(errors: dict) -> Response:
    unknown = any(problems == ["Unknown field."] for problems in errors.values())
    first_field = next(iter(errors))
    refused = HostedHarnessError(
        "unknown_field" if unknown else f"{first_field}_invalid",
        format_validation_error(errors),
    )
    return Response(refused.as_dict(), status=refused.status_code)


class RlUiRunsView(_RlUiView):
    @validated_request(
        query_serializer=RlUiRunsQuerySerializer,
        responses={200: RlUiRunListSerializer},
    )
    def get(self, request, environment_id=None, suite_release_id=None):
        target = self._target(
            request, environment_id=environment_id, suite_release_id=suite_release_id
        )
        page, page_size = self._page_args(request)
        return Response(
            rl_ui_runs.list_runs(request, target, page=page, page_size=page_size)
        )


class RlUiRunDetailView(_RlUiView):
    @validated_request(responses={200: RlUiRunDetailSerializer})
    def get(self, request, run_ref, environment_id=None, suite_release_id=None):
        target = self._target(
            request, environment_id=environment_id, suite_release_id=suite_release_id
        )
        return Response(rl_ui_runs.get_run(request, target, run_ref))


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
        target = self._target(
            request, environment_id=environment_id, suite_release_id=suite_release_id
        )
        return Response(
            rl_ui_runs.compare_runs(
                request,
                target,
                runs_param=request.query_params.get("runs"),
                checkpoints_param=request.query_params.get("checkpoints"),
                run_param=request.query_params.get("run"),
            )
        )

"""Run summary reads for Observe projects (single project and batch).

``GET /tracer/project/<project_id>/run-summary/?window=24h|7d|30d`` and
``GET /tracer/project/run-summary/?project_ids=a,b&window=24h``. Projects are
resolved with the project trace list's own scope (organization, workspace,
not deleted, Observe or experiment): a project outside it is a 404 with the
same body as a missing one, and in the batch form it is silently omitted.
"""

import uuid

import structlog
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.run_summary import (
    RunSummaryBatchQuerySerializer,
    RunSummaryBatchResponseSerializer,
    RunSummaryQuerySerializer,
    RunSummaryResponseSerializer,
)
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.run_summary import (
    DEFAULT_RUN_SUMMARY_WINDOW,
    MAX_RUN_SUMMARY_PROJECTS,
    RUN_SUMMARY_WINDOWS,
    project_run_summaries,
    resolve_window,
)
from tracer.views.trace import _project_queryset_for_request

logger = structlog.get_logger(__name__)

# The project trace list serves these project types.
_TRACE_LIST_TYPES = ("observe", "experiment")
_PROJECT_NOT_FOUND = "Project not found."
_ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}


def _scoped_project_ids(request, project_ids):
    """The ids among ``project_ids`` the request may read, in their order."""

    visible = {
        str(project_id)
        for project_id in _project_queryset_for_request(request)
        .filter(id__in=project_ids, trace_type__in=_TRACE_LIST_TYPES)
        .values_list("id", flat=True)
    }
    return [project_id for project_id in project_ids if project_id in visible]


class _RunSummaryMixin:
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _window(self, request):
        name = request.validated_query_data.get("window")
        if name is None:
            name = DEFAULT_RUN_SUMMARY_WINDOW
        if name not in RUN_SUMMARY_WINDOWS:
            return None, self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                "window must be one of 24h, 7d or 30d.",
                code="invalid_window",
            )
        return resolve_window(name), None

    def _read(self, project_ids, window):
        try:
            return project_run_summaries(project_ids, window), None
        except Exception as exc:
            if is_read_budget_error(exc) or is_clickhouse_query_error(exc):
                logger.warning(
                    "run_summary_query_unavailable",
                    project_count=len(project_ids),
                    error_type=type(exc).__name__,
                )
                return None, self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Run data is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )
            logger.exception(
                "run_summary_request_failed", error_type=type(exc).__name__
            )
            return None, self._gm.custom_error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Run data could not be loaded.",
                code="server_error",
            )


class ProjectRunSummaryView(_RunSummaryMixin, APIView):
    @validated_request(
        query_serializer=RunSummaryQuerySerializer,
        operation_id="tracer_project_run_summary_read",
        responses={200: RunSummaryResponseSerializer, **_ERROR_RESPONSES},
    )
    def get(self, request, project_id):
        window, error = self._window(request)
        if error is not None:
            return error
        project_ids = _scoped_project_ids(request, [str(project_id)])
        if not project_ids:
            return self._gm.not_found(_PROJECT_NOT_FOUND)
        summaries, error = self._read(project_ids, window)
        if error is not None:
            return error
        return self._gm.success_response(summaries[0])


class ProjectRunSummaryBatchView(_RunSummaryMixin, APIView):
    @validated_request(
        query_serializer=RunSummaryBatchQuerySerializer,
        operation_id="tracer_project_run_summary_batch",
        responses={200: RunSummaryBatchResponseSerializer, **_ERROR_RESPONSES},
    )
    def get(self, request):
        window, error = self._window(request)
        if error is not None:
            return error
        requested = list(
            dict.fromkeys(
                value.strip()
                for value in (
                    request.validated_query_data.get("project_ids") or ""
                ).split(",")
                if value.strip()
            )
        )
        if len(requested) > MAX_RUN_SUMMARY_PROJECTS:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                f"At most {MAX_RUN_SUMMARY_PROJECTS} project ids per request.",
                code="too_many_projects",
            )
        valid = []
        for value in requested:
            try:
                valid.append(str(uuid.UUID(value)))
            except ValueError:
                # Not an id: like an id outside the scope, it is omitted.
                continue
        project_ids = _scoped_project_ids(request, list(dict.fromkeys(valid)))
        summaries, error = self._read(project_ids, window)
        if error is not None:
            return error
        return self._gm.success_response({"window": window.name, "items": summaries})

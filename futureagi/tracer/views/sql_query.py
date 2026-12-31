from datetime import timedelta
from time import monotonic, sleep

from django.db import close_old_connections, connection
from django.http import HttpResponse
from django.utils import timezone
from drf_yasg import openapi
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from accounts.authentication import workspace_read_only
from agentcc.permissions import RefusesSupportWritesMixin
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ManagementAPIErrorResponseSerializer
from tracer.serializers.sql_query import (
    SQLCatalogSerializer,
    SQLEstimateSerializer,
    SQLExecutionSerializer,
    SQLExportSerializer,
    SQLHistorySerializer,
    SQLListSerializer,
    SQLProjectSerializer,
    SQLQueryInputSerializer,
    SQLResultQuerySerializer,
    SQLRunSavedSerializer,
    SQLRunSerializer,
    SQLSavedListSerializer,
    SQLSavedSerializer,
    SQLSaveSerializer,
    SQLWidgetResponseSerializer,
    SQLWidgetSerializer,
)
from tracer.sql_workbench import service
from tracer.sql_workbench.access import AccessDenied, Actor, authorize
from tracer.sql_workbench.catalog import (
    CATALOG_VERSION,
    IDENTITY_SEMANTICS,
    CatalogUnavailable,
    catalog,
)
from tracer.sql_workbench.compiler import MAX_RESULT_ROWS, UnsafeQuery
from tracer.sql_workbench.examples import examples
from tracer.sql_workbench.result_paging import page_snapshot
from tracer.sql_workbench.runner import (
    QueryUnavailable,
    derived_metrics_availability,
    sql_connection_availability,
)
from tracer.utils.agent_wait import place_to_wait

# Optional saved-query settings a PATCH changes only when the body names them.
SAVED_QUERY_SETTINGS = frozenset({"visibility", "chart", "window_hours"})


class SQLViewMixin:
    permission_classes = [IsAuthenticated]
    # Any single path segment reaches the view, which answers 404 for a value
    # that is not a UUID. A narrower route pattern would turn a malformed id
    # from an MCP tool into an unresolvable generated route (a server error)
    # instead of "not found". List-level actions (catalog, run, run-saved) are
    # routed before the detail pattern, so they are never read as an id.
    lookup_value_regex = r"[^/]+"

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # A value that is not a UUID is "not found" (after authentication),
        # never an unhandled database validation error.
        if "pk" in kwargs and service.object_id(kwargs["pk"]) is None:
            raise NotFound("Not found.")

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def actor(self):
        return Actor(
            self.request.user.id,
            getattr(getattr(self.request, "organization", None), "id", None),
            getattr(getattr(self.request, "workspace", None), "id", None),
        )

    def execution_response(self, snapshot, *, status=200, offset=0, limit=None):
        if limit is None and getattr(self.request, "mcp_response", False):
            limit = 100
        if limit is not None:
            snapshot = page_snapshot(snapshot, offset=offset, limit=limit)
        return Response(SQLExecutionSerializer(snapshot).data, status=status)

    def handle_exception(self, exc):
        if isinstance(exc, AccessDenied):
            exc = PermissionDenied(str(exc))
        elif isinstance(exc, UnsafeQuery | ValueError):
            exc = ValidationError({"detail": str(exc)})
        elif isinstance(exc, QueryUnavailable | CatalogUnavailable):
            return Response(build_error_envelope(str(exc), status_code=503), status=503)
        elif isinstance(exc, service.ResultNotReady | service.ResultExpired):
            status = 410 if isinstance(exc, service.ResultExpired) else 409
            return Response(
                build_error_envelope(str(exc), status_code=status), status=status
            )
        elif isinstance(exc, service.AdmissionFull):
            return Response(
                build_error_envelope(str(exc), status_code=429, code=exc.code),
                status=429,
            )
        return super().handle_exception(exc)


# How long run_sql waits for its rows before it answers with the job.
MCP_WAIT_SECONDS = 12.0


def _wait_for_mcp_job(actor, project_id, job):
    """The job once it finished, or as it stands after ``MCP_WAIT_SECONDS``.

    When enough other calls of this process already wait, the job is returned as
    it stands. Only its PostgreSQL row is read, with a fresh access check each
    time, and the connection is given back before each sleep.
    """
    if connection.in_atomic_block:
        # The job is sent to the worker when this transaction commits.
        return job
    if job.state in service.TERMINAL_STATES:
        return job
    with place_to_wait() as may_wait:
        if not may_wait:
            return job
        wait_until = monotonic() + MCP_WAIT_SECONDS
        delay = 0.1
        while job.state not in service.TERMINAL_STATES and monotonic() < wait_until:
            close_old_connections()
            sleep(delay)
            delay = min(delay * 1.5, 0.5)
            job = service.execution(actor, project_id, job.id)
    return job


@workspace_read_only
class SQLQueryViewSet(SQLViewMixin, ViewSet):
    """Read-only scans; creating a personal execution record grants no write access."""

    @action(detail=False, methods=["get"])
    @validated_request(
        query_serializer=SQLProjectSerializer, responses={200: SQLCatalogSerializer}
    )
    def catalog(self, request):
        actor = self.actor()
        project_id = request.validated_query_data["project_id"]
        project = authorize(actor, project_id)
        try:
            authorize(actor, project_id, write=True)
            can_save = True
        except AccessDenied:
            can_save = False
        metrics_available, reason = derived_metrics_availability()
        query_available, query_unavailable_reason = sql_connection_availability()
        return Response(
            {
                "version": CATALOG_VERSION,
                "identity_semantics": IDENTITY_SEMANTICS,
                "datasets": catalog(
                    metrics_available,
                    reason,
                    service.eval_results_unavailable_reason(project),
                ),
                # Vetted examples: ordinary SQL, compiled and scoped like any query.
                "examples": list(examples()),
                "max_rows": MAX_RESULT_ROWS,
                "max_window_days": 31,
                "can_save": can_save,
                "query_execution_available": query_available,
                "query_unavailable_reason": query_unavailable_reason,
            }
        )

    @action(detail=False, methods=["post"])
    @validated_request(
        request_serializer=SQLRunSerializer, responses={202: SQLExecutionSerializer}
    )
    def run(self, request):
        receipt = service.submit_receipt(self.actor(), **request.validated_data)
        job = receipt.job
        if getattr(request, "mcp_response", False):
            # A model needs the rows in this answer; the browser polls the job.
            job = _wait_for_mcp_job(
                self.actor(), request.validated_data["project_id"], job
            )
            snapshot = {**service.snapshot(job), "reused": receipt.reused}
            if snapshot["state"] in service.TERMINAL_STATES:
                return self.execution_response(snapshot)
            snapshot["error"] = (
                "The query is not finished yet; call get_sql_result with id "
                f"{job.id} and the same project_id."
            )
            return self.execution_response(snapshot, status=202)
        return self.execution_response(
            {**service.snapshot(job), "reused": receipt.reused}, status=202
        )

    @action(detail=False, methods=["post"])
    @validated_request(
        request_serializer=SQLQueryInputSerializer,
        responses={200: SQLEstimateSerializer},
    )
    def estimate(self, request):
        """Advisory index estimate of a query; never admits or blocks a run."""
        return Response(service.estimate(self.actor(), **request.validated_data))

    @action(detail=False, methods=["post"], url_path="run-saved")
    @validated_request(
        request_serializer=SQLRunSavedSerializer,
        responses={202: SQLExecutionSerializer},
    )
    def run_saved(self, request):
        data = request.validated_data
        saved = service.saved_query(
            self.actor(), data["project_id"], data["saved_query_id"]
        )
        end = data.get("end", timezone.now())
        start = data.get("start", end - timedelta(hours=saved.window_hours))
        job = service.submit(
            self.actor(),
            project_id=data["project_id"],
            sql=saved.sql,
            start=start,
            end=end,
            # Saved/dashboard runs have always created a fresh personal
            # execution, even if the editor just ran this same definition.
            reuse=False,
        )
        return self.execution_response(
            {**service.snapshot(job), "reused": False}, status=202
        )

    @validated_request(
        query_serializer=SQLListSerializer, responses={200: SQLHistorySerializer}
    )
    def list(self, request):
        return Response(
            SQLHistorySerializer(
                service.history(self.actor(), **request.validated_query_data)
            ).data
        )

    @validated_request(
        query_serializer=SQLResultQuerySerializer,
        responses={200: SQLExecutionSerializer},
    )
    def retrieve(self, request, pk=None):
        data = request.validated_query_data
        return self.execution_response(
            service.snapshot(service.execution(self.actor(), data["project_id"], pk)),
            offset=data["offset"],
            limit=data.get("limit"),
        )

    @action(detail=True, methods=["post"])
    @validated_request(
        request_serializer=SQLProjectSerializer, responses={200: SQLExecutionSerializer}
    )
    def cancel(self, request, pk=None):
        return self.execution_response(
            service.cancel(self.actor(), request.validated_data["project_id"], pk)
        )

    @action(detail=True, methods=["get"])
    @validated_request(
        query_serializer=SQLExportSerializer,
        responses={
            200: openapi.Response(
                "Bounded result download", schema=openapi.Schema(type=openapi.TYPE_FILE)
            ),
            409: ManagementAPIErrorResponseSerializer,
            410: ManagementAPIErrorResponseSerializer,
            503: ManagementAPIErrorResponseSerializer,
        },
    )
    def download(self, request, pk=None):
        data = request.validated_query_data
        payload, content_type = service.export_result(
            self.actor(), data["project_id"], pk, data["file_format"]
        )
        response = HttpResponse(payload, content_type=content_type)
        # No user-controlled filename or cacheable signed result URL.
        response["Content-Disposition"] = (
            f'attachment; filename="query-results.{data["file_format"]}"'
        )
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class SavedSQLQueryViewSet(RefusesSupportWritesMixin, SQLViewMixin, ViewSet):
    @validated_request(
        query_serializer=SQLListSerializer, responses={200: SQLSavedListSerializer}
    )
    def list(self, request):
        data = request.validated_query_data
        rows = list(
            service.saved_queries(self.actor(), data["project_id"]).order_by(
                "-created_at"
            )[data["offset"] : data["offset"] + 21]
        )
        return Response(
            {
                "items": SQLSavedSerializer(rows[:20], many=True).data,
                "has_more": len(rows) > 20,
            }
        )

    @validated_request(
        request_serializer=SQLSaveSerializer, responses={201: SQLSavedSerializer}
    )
    def create(self, request):
        return Response(
            SQLSavedSerializer(
                service.save_query(self.actor(), **request.validated_data)
            ).data,
            status=201,
        )

    @validated_request(
        query_serializer=SQLProjectSerializer, responses={200: SQLSavedSerializer}
    )
    def retrieve(self, request, pk=None):
        return Response(
            SQLSavedSerializer(
                service.saved_query(
                    self.actor(), request.validated_query_data["project_id"], pk
                )
            ).data
        )

    @validated_request(
        request_serializer=SQLSaveSerializer, responses={200: SQLSavedSerializer}
    )
    def partial_update(self, request, pk=None):
        # The save serializer fills omitted settings with create defaults. Pass
        # on only the settings the client sent, so a rename keeps the sharing,
        # chart and window that dashboards built on this query rely on.
        changes = {
            key: value
            for key, value in request.validated_data.items()
            if key not in SAVED_QUERY_SETTINGS or key in request.data
        }
        return Response(
            SQLSavedSerializer(service.update_saved(self.actor(), pk, **changes)).data
        )

    @validated_request(
        query_serializer=SQLProjectSerializer, responses={204: "Deleted"}
    )
    def destroy(self, request, pk=None):
        service.delete_saved(
            self.actor(), request.validated_query_data["project_id"], pk
        )
        return Response(status=204)

    @action(detail=True, methods=["post"], url_path="add-widget")
    @validated_request(
        request_serializer=SQLWidgetSerializer,
        responses={201: SQLWidgetResponseSerializer},
    )
    def add_widget(self, request, pk=None):
        widget = service.add_widget(self.actor(), saved_id=pk, **request.validated_data)
        return Response(
            {"id": widget.id, "dashboard_id": widget.dashboard_id}, status=201
        )

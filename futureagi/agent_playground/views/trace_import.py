import structlog
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agent_playground.serializers.contracts import (
    AGENT_PLAYGROUND_ERROR_RESPONSES,
    AgentPlaygroundErrorResponseSerializer,
)
from agent_playground.serializers.trace_import import (
    TraceToGraphRequestSerializer,
    TraceToGraphResponseSerializer,
)
from agent_playground.services.trace_to_graph import convert_trace_to_graph
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailReadUnavailable
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryContentUnavailable,
    TrajectoryHydrationUnavailable,
)

logger = structlog.get_logger(__name__)


def _resolve_trace(request, trace_id: str, project_id) -> Trace | None:
    """The trace as trace detail resolves it, or ``None`` outside the caller's scope.

    Collector traces live only in ClickHouse. The caller's projects come from
    Postgres: the projects of the request's workspace, read again with the
    caller's current access to it (``request_authority``), optionally pinned
    to ``project_id``. Among them the newest live copy of the trace wins
    (``query_builders/trace_detail.py`` and ``read_trace_detail``). A scope
    larger than trace detail's cap is refused, as trace detail refuses it,
    rather than searched in part.
    """
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.eval_loader import trace_from_ch_row
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        _MAX_ACCESSIBLE_PROJECTS,
    )
    from tracer.utils.request_authority import project_queryset_for_request

    project_scope = project_queryset_for_request(request)
    if project_id:
        project_scope = project_scope.filter(id=project_id)
    project_ids = project_scope.values_list("id", flat=True)
    authorized_project_ids = [
        str(value) for value in project_ids[: _MAX_ACCESSIBLE_PROJECTS + 1]
    ]
    if len(authorized_project_ids) > _MAX_ACCESSIBLE_PROJECTS:
        raise TraceDetailReadUnavailable("project_scope_too_large")

    with get_reader() as reader:
        resolved_project_id = reader.newest_trace_project(
            trace_id, authorized_project_ids
        )
        if not resolved_project_id:
            return None
        row = reader.get_trace_row(trace_id, project_id=resolved_project_id)
    if row:
        return trace_from_ch_row(row)
    return Trace(id=trace_id, project_id=resolved_project_id)


class TraceToGraphView(APIView):
    """
    POST /agent-playground/graphs/from-trace/

    Create a new agent playground graph from a trace's LLM spans.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=TraceToGraphRequestSerializer,
        responses={
            201: TraceToGraphResponseSerializer,
            **AGENT_PLAYGROUND_ERROR_RESPONSES,
            503: AgentPlaygroundErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        trace_id = str(request.validated_data["trace_id"])
        project_id = request.validated_data.get("project_id")

        try:
            trace = _resolve_trace(request, trace_id, project_id)
            if trace is None:
                return self._gm.not_found("Trace not found")

            graph, version = convert_trace_to_graph(
                trace=trace,
                user=request.user,
                organization=request.organization,
                workspace=request.workspace,
            )
            return self._gm.create_response(
                {
                    "graph_id": str(graph.id),
                    "version_id": str(version.id),
                }
            )
        except ValidationError as e:
            return self._gm.bad_request(" ".join(e.messages))
        except (TrajectoryContentUnavailable, TrajectoryHydrationUnavailable):
            # The global handler answers 503: the trace's content cannot be
            # read, which is not a server fault and never a preview.
            raise
        except TraceDetailReadUnavailable as exc:
            # The trace detail view's answer to the same refusal.
            logger.warning(
                "trace_to_graph_bounded_read_incomplete",
                trace_id=trace_id,
                error_code=exc.code,
            )
            if exc.code == "project_scope_too_large":
                # The scope limit is fixed, so a retry never clears it: say how
                # to narrow the search instead.
                return self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST,
                    "Too many readable projects to search for this trace. "
                    "Pass project_id to look it up.",
                    code="project_scope_too_large",
                )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Trace details are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception:
            logger.exception("Error creating graph from trace", trace_id=trace_id)
            return self._gm.internal_server_error_response(
                "Failed to create graph from trace"
            )

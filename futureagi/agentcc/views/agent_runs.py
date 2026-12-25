from datetime import timedelta

from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param
from rest_framework.viewsets import GenericViewSet

from agentcc.models import AgentccRequestLog
from agentcc.request_log_scope import OrganizationRequestLogScopeMixin
from agentcc.serializers.agent_runs import (
    AgentRunListQuerySerializer,
    AgentRunPageSerializer,
    AgentRunSerializer,
    AgentRunSummaryQuerySerializer,
    AgentRunSummaryResponseSerializer,
    AgentRunSummarySerializer,
)
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services.agent_runs import run_ids, run_summary, runs
from agentcc.services.read_time_limit import limit_read_time
from tfc.utils.api_contracts import ExplicitQueryAutoSchema, validated_request
from tfc.utils.general_methods import GeneralMethods


class AgentccAgentRunViewSet(OrganizationRequestLogScopeMixin, GenericViewSet):
    """Agent runs over the request logs the requester sees in Logs."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentRunSerializer
    queryset = AgentccRequestLog.no_workspace_objects.all()
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=AgentRunListQuerySerializer,
        responses={200: AgentRunPageSerializer, 400: AgentccErrorResponseSerializer},
        auto_schema=ExplicitQueryAutoSchema,
    )
    @limit_read_time
    def list(self, request, *args, **kwargs):
        """Runs with a request in the period, added up over that period."""
        query = request.validated_query_data
        now = timezone.now()
        as_of = min(query.get("as_of", now), now)
        before = query.get("started_before")
        after = query.get("started_after") or (
            (before or as_of) - timedelta(days=query["days"])
        )
        # By when a request was stored, not by when it started: a call that was
        # under way at as_of is stored later, with an earlier start.
        logs = self.get_queryset().filter(created_at__lte=as_of, started_at__gte=after)
        if before:
            logs = logs.filter(started_at__lte=before)

        ids = run_ids(
            logs, search=query.get("search", "").strip(), ordering=query["ordering"]
        )
        try:
            page = self.paginate_queryset(ids)
        except NotFound:
            # Runs leave the period as time passes, so a kept page can be past
            # the end. The count tells the reader where the end is now.
            return Response(
                {
                    "count": ids.count(),
                    "next": None,
                    "previous": None,
                    "results": [],
                    "as_of": as_of,
                }
            )
        response = self.get_paginated_response(
            AgentRunSerializer(runs(logs, list(page or [])), many=True).data
        )
        response.data["as_of"] = as_of
        for link in ("next", "previous"):
            if url := response.data[link]:
                response.data[link] = replace_query_param(
                    url, "as_of", as_of.isoformat()
                )
        return response

    @validated_request(
        query_serializer=AgentRunSummaryQuerySerializer,
        responses={
            200: AgentRunSummaryResponseSerializer,
            400: AgentccErrorResponseSerializer,
            404: AgentccErrorResponseSerializer,
        },
        auto_schema=ExplicitQueryAutoSchema,
    )
    @action(detail=False, methods=["get"], pagination_class=None)
    @limit_read_time
    def summary(self, request):
        """One run over all of its stored requests, by step and by model."""
        run = run_summary(self.get_queryset(), request.validated_query_data["run_id"])
        if run is None:
            return self._gm.not_found("No requests carry this run id")
        return self._gm.success_response(AgentRunSummarySerializer(run).data)

"""
Why entry points: the small "See why" links on numbers that moved, and the
week's change count beside Reports and on Topics.

POST /tracer/why/lookup/           whether each number has an explanation to
                                   open, or a change that fits it (E46)
GET  /tracer/why/changes-summary/  the window's changes, how many moved a
                                   number, and how many are new (E47)

Both need the Insights entitlement and the explainer switched on for the
organization (404 while it is off), and read only projects in the caller's
scope. The lookup is a read-only POST, so Viewers may make it. Neither ever
calls a model.
"""

from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.why_entry import (
    WhyChangesSummaryQuerySerializer,
    WhyChangesSummaryResponseSerializer,
    WhyLookupRequestSerializer,
    WhyLookupResponseSerializer,
)
from tracer.services.why import lookup as why_lookup
from tracer.views._license import InsightsLicenseRequired
from tracer.views.why import ERROR_RESPONSES, _project, _read, why_gated


@workspace_read_only
class WhyLookupView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @why_gated
    @validated_request(
        request_serializer=WhyLookupRequestSerializer,
        responses={200: WhyLookupResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """For each query, the explanation to open, or the change that fits
        the move by timing, or nothing (``clickable`` false). A read out of
        budget leaves a query not clickable rather than failing."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        results = why_lookup.lookup(project, data["queries"])
        return self._gm.success_response({"results": results})


class WhyChangesSummaryView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @why_gated
    @validated_request(
        query_serializer=WhyChangesSummaryQuerySerializer,
        responses={200: WhyChangesSummaryResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """The window's changes: how many, how many moved a number, and how
        many came after ``seen_at``; with ``include_events``, the list."""
        data = request.validated_query_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        return _read(
            self._gm,
            lambda: why_lookup.changes_summary(
                project,
                data["start"],
                data["end"],
                seen_at=data.get("seen_at"),
                include_events=bool(data.get("include_events")),
            ),
        )

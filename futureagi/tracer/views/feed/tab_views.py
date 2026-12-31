"""
Per-tab endpoints for the Error Feed detail view.

- GET  /tracer/feed/issues/{cluster_id}/overview/      → FeedOverviewView
- GET  /tracer/feed/issues/{cluster_id}/traces/        → FeedTracesView
- GET  /tracer/feed/issues/{cluster_id}/trends/        → FeedTrendsView
- GET  /tracer/feed/issues/{cluster_id}/sidebar/       → FeedSidebarView
- GET  /tracer/feed/issues/{cluster_id}/root-cause/    → FeedRootCauseView
- POST /tracer/feed/issues/{cluster_id}/deep-analysis/ → FeedDeepAnalysisView
- GET  /tracer/feed/issues/{cluster_id}/rca-trace/     → FeedRcaTraceView
"""

import structlog
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.feed import (
    DeepAnalysisApiResponseSerializer,
    DeepAnalysisBodySerializer,
    DeepAnalysisDispatchApiResponseSerializer,
    DeepAnalysisDispatchResponseSerializer,
    DeepAnalysisQuerySerializer,
    DeepAnalysisResponseSerializer,
    FeedSidebarApiResponseSerializer,
    FeedSidebarQuerySerializer,
    FeedSidebarSerializer,
    OverviewApiResponseSerializer,
    OverviewQuerySerializer,
    OverviewResponseSerializer,
    RcaTraceApiResponseSerializer,
    RcaTraceResponseSerializer,
    TracesTabApiResponseSerializer,
    TracesTabQuerySerializer,
    TracesTabResponseSerializer,
    TrendsTabApiResponseSerializer,
    TrendsTabQuerySerializer,
    TrendsTabResponseSerializer,
)
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    TraceEvidenceUnavailable,
    request_organization,
    request_recording_memo,
)
from tracer.utils import feed as feed_service
from tracer.views.feed._failures import failed_response
from tracer.views.feed._permissions import (
    ErrorFeedLicenseRequired,
    resolve_requested_project_ids,
)

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
}


def _accessible_project_ids_or_response(request, gm):
    project_ids = resolve_requested_project_ids(request, None)
    if project_ids is None:
        return None, gm.forbidden_response("Access denied to this project")
    if not project_ids:
        return None, gm.forbidden_response("User not associated with an organization")
    return project_ids, None


def _recordings_unavailable_response(gm, tab: str, cluster_id: str, exc: Exception):
    """The answer of a tab whose traces' recording gate reached no verdict
    (a read of its traces or a recording lookup failed): nothing of it is
    served, with the status, code and wording the trace detail answers its
    own with."""
    logger.warning(
        "feed_tab_recordings_unavailable",
        tab=tab,
        cluster_id=cluster_id,
        error_type=type(exc.__cause__ or exc).__name__,
    )
    return gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Issue data is temporarily unavailable. Please retry.",
        code="service_unavailable",
    )


class FeedOverviewView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/issues/{cluster_id}/overview/"""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=OverviewQuerySerializer,
        responses={200: OverviewApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request, cluster_id: str):
        params = request.validated_query_data
        project_ids, response = _accessible_project_ids_or_response(request, self._gm)
        if response is not None:
            return response

        try:
            result = feed_service.get_overview_tab(
                cluster_id,
                project_ids,
                rep_limit=params.get("rep_limit", 20),
                organization=request_organization(request),
            )
        except (TraceEvidenceUnavailable, RecordingLookupUnavailable) as exc:
            return _recordings_unavailable_response(
                self._gm, "overview", cluster_id, exc
            )
        except Exception as exc:
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_overview_failed",
                "Failed to fetch overview",
                cluster_id=cluster_id,
            )

        if result is None:
            return self._gm.not_found(f"Cluster {cluster_id} not found")

        return self._gm.success_response(OverviewResponseSerializer(result).data)


class FeedTracesView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/issues/{cluster_id}/traces/"""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=TracesTabQuerySerializer,
        responses={200: TracesTabApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request, cluster_id: str):
        params = request.validated_query_data
        project_ids, response = _accessible_project_ids_or_response(request, self._gm)
        if response is not None:
            return response

        try:
            result = feed_service.get_traces_tab(
                cluster_id,
                project_ids,
                limit=params.get("limit", 50),
                offset=params.get("offset", 0),
                organization=request_organization(request),
                search=params.get("search", ""),
            )
        except (TraceEvidenceUnavailable, RecordingLookupUnavailable) as exc:
            return _recordings_unavailable_response(self._gm, "traces", cluster_id, exc)
        except Exception as exc:
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_traces_failed",
                "Failed to fetch traces",
                cluster_id=cluster_id,
            )

        if result is None:
            return self._gm.not_found(f"Cluster {cluster_id} not found")

        return self._gm.success_response(TracesTabResponseSerializer(result).data)


class FeedTrendsView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/issues/{cluster_id}/trends/"""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=TrendsTabQuerySerializer,
        responses={200: TrendsTabApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request, cluster_id: str):
        days = request.validated_query_data.get("days", 14)
        tz = request.validated_query_data.get("tz")
        project_ids, response = _accessible_project_ids_or_response(request, self._gm)
        if response is not None:
            return response

        try:
            result = feed_service.get_trends_tab(
                cluster_id, project_ids, days=days, tz=tz
            )
        except Exception as exc:
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_trends_failed",
                "Failed to fetch trends",
                cluster_id=cluster_id,
            )

        if result is None:
            return self._gm.not_found(f"Cluster {cluster_id} not found")

        return self._gm.success_response(TrendsTabResponseSerializer(result).data)


class FeedSidebarView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/issues/{cluster_id}/sidebar/

    Accepts an optional ``?trace_id=`` query param. When present, the
    trace-level sections (AI Metadata + Evaluations) are computed for
    that trace instead of the cluster's latest, keeping the sidebar in
    sync with the Overview tab's trace selection.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=FeedSidebarQuerySerializer,
        responses={200: FeedSidebarApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request, cluster_id: str):
        trace_id = request.validated_query_data.get("trace_id") or None
        project_ids, response = _accessible_project_ids_or_response(request, self._gm)
        if response is not None:
            return response

        try:
            result = feed_service.get_sidebar(
                cluster_id,
                project_ids,
                trace_id=trace_id,
                organization=request_organization(request),
                memo=request_recording_memo(request),
            )
        except (RecordingLookupUnavailable, TraceEvidenceUnavailable) as exc:
            logger.warning(
                "feed_sidebar_recordings_unavailable",
                cluster_id=cluster_id,
                trace_id=trace_id,
                error_type=type(exc.__cause__ or exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Sidebar is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_sidebar_failed",
                "Failed to fetch sidebar",
                cluster_id=cluster_id,
            )

        if result is None:
            return self._gm.not_found(f"Cluster {cluster_id} not found")

        return self._gm.success_response(FeedSidebarSerializer(result).data)


class FeedRootCauseView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/issues/{cluster_id}/root-cause/?trace_id=X

    Read cached deep-analysis results for a single trace within the
    cluster. The frontend hits this on mount (to show existing results)
    and polls it after a POST to /deep-analysis/ until ``status`` flips
    from ``running`` to ``done`` or ``failed``.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=DeepAnalysisQuerySerializer,
        responses={200: DeepAnalysisApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request, cluster_id: str):
        trace_id = request.validated_query_data["trace_id"]
        project_ids, response = _accessible_project_ids_or_response(request, self._gm)
        if response is not None:
            return response

        try:
            result = feed_service.get_deep_analysis(
                cluster_id,
                project_ids,
                trace_id=trace_id,
                organization=request_organization(request),
                memo=request_recording_memo(request),
            )
        except (RecordingLookupUnavailable, TraceEvidenceUnavailable) as exc:
            logger.warning(
                "feed_root_cause_recordings_unavailable",
                cluster_id=cluster_id,
                trace_id=trace_id,
                error_type=type(exc.__cause__ or exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Root cause analysis is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except Exception as exc:
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_root_cause_failed",
                "Failed to fetch deep analysis",
                cluster_id=cluster_id,
                trace_id=trace_id,
            )

        if result is None:
            return self._gm.not_found(
                f"Trace {trace_id} is not part of cluster {cluster_id}"
            )

        return self._gm.success_response(DeepAnalysisResponseSerializer(result).data)


class FeedDeepAnalysisView(ErrorFeedLicenseRequired, APIView):
    """POST /tracer/feed/issues/{cluster_id}/deep-analysis/

    Body: ``{trace_id, force?}``. On first click (``force=False``),
    returns the cached result if one exists without re-running; on an
    explicit Re-run click (``force=True``), deletes the cached
    analysis and dispatches a fresh Temporal run. Always returns 202
    with a status the frontend can switch on.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=DeepAnalysisBodySerializer,
        responses={200: DeepAnalysisDispatchApiResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request, cluster_id: str):
        trace_id = request.validated_data["trace_id"]
        force = request.validated_data.get("force", False)
        project_ids, response = _accessible_project_ids_or_response(request, self._gm)
        if response is not None:
            return response

        try:
            result = feed_service.dispatch_deep_analysis(
                cluster_id, project_ids, trace_id=trace_id, force=force
            )
        except Exception as exc:
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_deep_analysis_dispatch_failed",
                "Failed to dispatch deep analysis",
                cluster_id=cluster_id,
                trace_id=trace_id,
            )

        if result is None:
            return self._gm.not_found(
                f"Trace {trace_id} is not part of cluster {cluster_id}"
            )

        return self._gm.success_response(
            DeepAnalysisDispatchResponseSerializer(result).data
        )


class FeedRcaTraceView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/issues/{cluster_id}/rca-trace/"""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        responses={200: RcaTraceApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request, cluster_id: str):
        project_ids, response = _accessible_project_ids_or_response(request, self._gm)
        if response is not None:
            return response

        try:
            trace = feed_service.get_rca_trace(cluster_id, project_ids)
        except Exception as exc:
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_rca_trace_failed",
                "Failed to fetch RCA trace",
                cluster_id=cluster_id,
            )

        if trace is None:
            return self._gm.not_found(f"Cluster {cluster_id} not found")

        return self._gm.success_response(
            RcaTraceResponseSerializer({"trace": trace}).data
        )

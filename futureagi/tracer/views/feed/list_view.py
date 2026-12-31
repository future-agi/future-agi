"""
Feed list + stats endpoints.

- GET /tracer/feed/issues/       → FeedListView
- GET /tracer/feed/issues/stats/ → FeedStatsView
"""

import structlog
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.logging.feed_stages import FeedStages
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.feed import (
    FeedListApiResponseSerializer,
    FeedListQuerySerializer,
    FeedListResponseSerializer,
    FeedStatsApiResponseSerializer,
    FeedStatsQuerySerializer,
    FeedStatsSerializer,
)
from tracer.utils import feed as feed_service
from tracer.views.feed._failures import failed_response
from tracer.views.feed._permissions import (
    ErrorFeedLicenseRequired,
    is_authorized_empty_feed_scope,
    resolve_requested_project_ids,
)

logger = structlog.get_logger(__name__)

NO_ORGANIZATION_MESSAGE = "User not associated with an organization"

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
}


class FeedListView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/issues/ — paginated cluster list with filters/sort."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    _stages: FeedStages | None = None

    def dispatch(self, request, *args, **kwargs):
        self._stages = FeedStages.begin(request)
        if self._stages is None:
            return super().dispatch(request, *args, **kwargs)
        response = failure = None
        try:
            response = super().dispatch(request, *args, **kwargs)
            return response
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                self._stages.finish(response, failure)
            except Exception:  # noqa: BLE001, S110
                # Fail open for business, closed for fields; no recursive Sentry/log sink.
                pass  # A partial write must not replace a dispatch result or failure.

    def handle_exception(self, exc):
        if self._stages is not None:
            self._stages.move()
            if self._stages.outcome != "not_admitted":
                self._stages.outcome = "error"
        return super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        # Validation and permission refusals may not have reached get().
        if self._stages is not None:
            self._stages.move()
        return super().finalize_response(request, response, *args, **kwargs)

    @validated_request(
        query_serializer=FeedListQuerySerializer,
        responses={200: FeedListApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        params = request.validated_query_data
        requested_project_ids = params.get("project_id")
        project_ids = resolve_requested_project_ids(request, requested_project_ids)
        if project_ids is None:
            if self._stages is not None:
                self._stages.move()
            return self._gm.forbidden_response("Access denied to this project")
        # An empty list is only a denial when the request has no established
        # organization; a valid scope with zero projects lists as empty
        # (TH-8209). The service handles an empty id list without reads.
        if not project_ids and not is_authorized_empty_feed_scope(request):
            if self._stages is not None:
                self._stages.move()
            return self._gm.forbidden_response(NO_ORGANIZATION_MESSAGE)

        stages = self._stages
        if stages is not None:
            stages.move()
            stages.outcome = "error"
        try:
            result = feed_service.list_feed_issues(
                project_ids=project_ids,
                stages=stages,
                search=params.get("search") or None,
                status=params.get("status"),
                severity=params.get("severity"),
                fix_layer=params.get("fix_layer") or None,
                source=params.get("source"),
                issue_group=params.get("issue_group") or None,
                time_range_days=params.get("time_range_days"),
                sort_by=params.get("sort_by", "last_seen"),
                sort_dir=params.get("sort_dir", "desc"),
                limit=params.get("limit", 25),
                offset=params.get("offset", 0),
            )
        except Exception as exc:
            if stages is not None:
                stages.outcome = "error"
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_list_failed",
                "Failed to fetch feed issues",
            )

        if stages is not None:
            stages.move("response")
        try:
            data = FeedListResponseSerializer(result).data
            for item, row in zip(data["data"], result.data, strict=False):
                item["root_cause_preview"] = row.root_cause_preview
            return self._gm.success_response(data)
        finally:
            if stages is not None:
                stages.move()


class FeedStatsView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/issues/stats/ — top stats bar totals."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=FeedStatsQuerySerializer,
        responses={200: FeedStatsApiResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        params = request.validated_query_data
        requested_project_ids = params.get("project_id")
        project_ids = resolve_requested_project_ids(request, requested_project_ids)
        if project_ids is None:
            return self._gm.forbidden_response("Access denied to this project")
        if not project_ids and not is_authorized_empty_feed_scope(request):
            return self._gm.forbidden_response(NO_ORGANIZATION_MESSAGE)

        try:
            result = feed_service.get_feed_stats(
                project_ids=project_ids,
                time_range_days=params.get("time_range_days"),
            )
        except Exception as exc:
            return failed_response(
                self._gm,
                logger,
                exc,
                "feed_stats_failed",
                "Failed to fetch feed stats",
            )

        data = FeedStatsSerializer(result).data
        return self._gm.success_response(data)

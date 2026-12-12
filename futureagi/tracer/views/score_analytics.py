"""Score analytics tab of an Observe project (distribution, trend, agreement)."""

import structlog
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.score_analytics import (
    ScoreAnalyticsQuerySerializer,
    ScoreAnalyticsResponseSerializer,
)
from tracer.services.score_analytics import (
    ScoreAnalyticsInvalidData,
    ScoreAnalyticsReadBoundExceeded,
    project_label,
    score_analytics,
)
from tracer.utils.workspace_scope import (
    get_request_organization,
    project_queryset_for_request,
)

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = dict.fromkeys((400, 401, 403, 404), ApiErrorResponseSerializer)
PROJECT_NOT_FOUND = "Project not found."
SCORE_NOT_FOUND = "Score not found."


class ScoreAnalyticsView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ScoreAnalyticsQuerySerializer,
        responses={200: ScoreAnalyticsResponseSerializer, **ERROR_RESPONSES},
        operation_id="score_analytics_retrieve",
    )
    def get(self, request):
        gm = GeneralMethods(request=request)
        query = request.validated_query_data
        organization = get_request_organization(request)
        project = (
            project_queryset_for_request(request).filter(pk=query["project_id"]).first()
        )
        if organization is None or project is None:
            return gm.not_found(PROJECT_NOT_FOUND)

        labels = {}
        for key in ("label_id", "compare_label_id"):
            if not query.get(key):
                continue
            label = project_label(project, organization, query[key])
            if label is None:
                return gm.not_found(SCORE_NOT_FOUND)
            labels[key] = label

        try:
            report = score_analytics(
                project,
                organization,
                start=query["start_date"],
                end=query["end_date"],
                label=labels.get("label_id"),
                compare_label=labels.get("compare_label_id"),
                filters={
                    key: query[key]
                    for key in ("score_source", "source_type", "annotator_id")
                    if query.get(key)
                },
                bins=query["bins"],
            )
        except ScoreAnalyticsReadBoundExceeded as exc:
            logger.info(
                "score_analytics_read_bound_exceeded", project_id=str(project.id)
            )
            return gm.bad_request(str(exc))
        except ScoreAnalyticsInvalidData as exc:
            logger.info("score_analytics_invalid_data", project_id=str(project.id))
            return gm.bad_request(str(exc))
        return gm.success_response(ScoreAnalyticsResponseSerializer(report).data)

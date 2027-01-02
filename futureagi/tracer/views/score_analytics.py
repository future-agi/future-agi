"""The Annotation scores tab of an Observe project: all its scores, and one."""

from zoneinfo import ZoneInfo

import structlog
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.utils.score_recording_gate import ScoreRecordingGate
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.score_analytics import (
    ScoreAnalyticsEnvelopeSerializer,
    ScoreAnalyticsQuerySerializer,
    ScoreAnalyticsResponseSerializer,
    ScoreOverviewEnvelopeSerializer,
    ScoreOverviewQuerySerializer,
    ScoreOverviewResponseSerializer,
    ScoreWhereEnvelopeSerializer,
    ScoreWhereQuerySerializer,
    ScoreWhereSerializer,
    ScoreWrittenEnvelopeSerializer,
    ScoreWrittenPageSerializer,
    ScoreWrittenQuerySerializer,
)
from tracer.services.score_analytics import (
    ScoreAnalyticsInvalidData,
    ScoreAnalyticsReadBoundExceeded,
    project_label,
    window_tz,
)
from tracer.services.score_details import (
    hold_back_recordings,
    score_report,
    written_page,
)
from tracer.services.score_overview import score_overview
from tracer.services.score_where import score_where
from tracer.utils.workspace_scope import (
    get_request_organization,
    project_queryset_for_request,
)

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = dict.fromkeys((400, 401, 403, 404), ApiErrorResponseSerializer)
PROJECT_NOT_FOUND = "Project not found."
SCORE_NOT_FOUND = "Score not found."
SCORE_FILTERS = ("score_source", "source_type", "annotator_id")


def _project_for(request, project_id):
    """The caller's organization and the project, when it is in a workspace
    the caller can read. Either may be None."""
    return (
        get_request_organization(request),
        project_queryset_for_request(request).filter(pk=project_id).first(),
    )


def _score_filters(query):
    return {key: query[key] for key in SCORE_FILTERS if query.get(key)}


def _recording_gate(request, project):
    return ScoreRecordingGate.for_request(request, project_ids=[str(project.id)])


class ScoreAnalyticsView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ScoreAnalyticsQuerySerializer,
        responses={200: ScoreAnalyticsEnvelopeSerializer, **ERROR_RESPONSES},
        operation_id="score_analytics_retrieve",
    )
    def get(self, request):
        gm = GeneralMethods(request=request)
        query = request.validated_query_data
        organization, project = _project_for(request, query["project_id"])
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
            report = score_report(
                project,
                organization,
                start=query["start_date"],
                end=query["end_date"],
                label=labels.get("label_id"),
                compare_label=labels.get("compare_label_id"),
                filters=_score_filters(query),
                bins=query["bins"],
                tz=(
                    ZoneInfo(query["timezone"])
                    if query.get("timezone")
                    else window_tz(query["start_date"], query["end_date"])
                ),
                category=query.get("category"),
            )
        except ScoreAnalyticsReadBoundExceeded as exc:
            logger.info(
                "score_analytics_read_bound_exceeded", project_id=str(project.id)
            )
            return gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code="too_many_scores"
            )
        except ScoreAnalyticsInvalidData as exc:
            logger.info("score_analytics_invalid_data", project_id=str(project.id))
            return gm.bad_request(str(exc))
        if report["details"] is not None:
            hold_back_recordings(
                _recording_gate(request, project), project, report["details"]
            )
        return gm.success_response(ScoreAnalyticsResponseSerializer(report).data)


class ScoreWrittenView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ScoreWrittenQuerySerializer,
        responses={200: ScoreWrittenEnvelopeSerializer, **ERROR_RESPONSES},
        operation_id="score_analytics_written",
    )
    def get(self, request):
        """The written answers of a text score, or the comments left beside
        the answers of any other: the latest first, a page at a time."""
        gm = GeneralMethods(request=request)
        query = request.validated_query_data
        organization, project = _project_for(request, query["project_id"])
        if organization is None or project is None:
            return gm.not_found(PROJECT_NOT_FOUND)
        label = project_label(project, organization, query["label_id"])
        if label is None:
            return gm.not_found(SCORE_NOT_FOUND)
        page = written_page(
            project,
            organization,
            label,
            start=query["start_date"],
            end=query["end_date"],
            filters=_score_filters(query),
            search=query["search"],
            offset=query["offset"],
            limit=query["limit"],
        )
        hold_back_recordings(_recording_gate(request, project), project, page)
        return gm.success_response(ScoreWrittenPageSerializer(page).data)


class ScoreWhereView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ScoreWhereQuerySerializer,
        responses={200: ScoreWhereEnvelopeSerializer, **ERROR_RESPONSES},
        operation_id="score_analytics_where",
    )
    def get(self, request):
        """The result of one score by the attributes of the scored traces (a
        topic, a model): each value against the rest, now and before."""
        gm = GeneralMethods(request=request)
        query = request.validated_query_data
        organization, project = _project_for(request, query["project_id"])
        if organization is None or project is None:
            return gm.not_found(PROJECT_NOT_FOUND)
        label = project_label(project, organization, query["label_id"])
        if label is None:
            return gm.not_found(SCORE_NOT_FOUND)
        report = score_where(
            project,
            organization,
            label,
            start=query["start_date"],
            end=query["end_date"],
            filters=_score_filters(query),
            category=query.get("category"),
        )
        return gm.success_response(ScoreWhereSerializer(report).data)


class ScoreOverviewView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ScoreOverviewQuerySerializer,
        responses={200: ScoreOverviewEnvelopeSerializer, **ERROR_RESPONSES},
        operation_id="score_analytics_overview",
    )
    def get(self, request):
        """Every score of the project in one answer: what was said, how it
        spreads, the change against the period before and who gave it."""
        gm = GeneralMethods(request=request)
        query = request.validated_query_data
        organization, project = _project_for(request, query["project_id"])
        if organization is None or project is None:
            return gm.not_found(PROJECT_NOT_FOUND)
        report = score_overview(
            project,
            organization,
            start=query["start_date"],
            end=query["end_date"],
            filters=_score_filters(query),
        )
        return gm.success_response(ScoreOverviewResponseSerializer(report).data)

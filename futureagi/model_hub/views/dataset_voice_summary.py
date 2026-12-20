"""Read-only voice summary for a scoped dataset's persisted run evidence."""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    ModelHubErrorResponseSerializer,
)
from model_hub.serializers.dataset_voice_summary import (
    DatasetVoiceSummaryQuerySerializer,
    DatasetVoiceSummaryResponseSerializer,
)
from model_hub.services.dataset_voice_summary import dataset_voice_summary
from model_hub.services.results_catalog import ResultsReadError
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods


class DatasetVoiceSummaryView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=DatasetVoiceSummaryQuerySerializer,
        responses={
            200: DatasetVoiceSummaryResponseSerializer,
            401: ModelHubErrorResponseSerializer,
            503: ModelHubErrorResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_voice_summary_read",
        operation_description="Stored call facts and voice metrics. Read-only.",
    )
    @primary_required
    def get(self, request, dataset_id):
        try:
            data = dataset_voice_summary(
                request, dataset_id, request.validated_query_data
            )
            return GeneralMethods().success_response(data)
        except ResultsReadError as exc:
            return Response(
                build_error_envelope(str(exc), status_code=exc.status),
                status=exc.status,
            )

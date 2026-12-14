from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.results_runs import (
    ExperimentTrendQuerySerializer,
    ExperimentTrendResponseSerializer,
)
from model_hub.services.experiment_trend import experiment_trend
from model_hub.services.results_catalog import ResultsReadError
from model_hub.services.results_grid import bound_response
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods


class ExperimentTrendView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ExperimentTrendQuerySerializer,
        responses={200: ExperimentTrendResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_experiment_trend",
        operation_description="Each evaluator's score across a dataset's finished runs, from the stored run summaries: the mean for a numeric evaluator, the pass rate for a pass/fail one, one point per finished run, oldest first. Covers at most the newest 200 runs (truncated says whether older ones were left out). Quick tests and runs the lists hide are excluded; the baseline run is marked. A dataset outside the caller's organization or workspace, or deleted, is a 404. Nothing is re-scored; no writes.",
    )
    @primary_required
    def get(self, request, dataset_id):
        try:
            data = experiment_trend(request, dataset_id)
            return GeneralMethods().success_response(bound_response(data))
        except ResultsReadError as exc:
            return Response(
                build_error_envelope(str(exc), status_code=exc.status),
                status=exc.status,
            )

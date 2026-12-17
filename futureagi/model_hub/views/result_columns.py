"""Workspace-scoped retained result columns and computed previews."""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.result_columns import (
    ResultColumnsRequestSerializer,
    ResultColumnsResponseSerializer,
    ResultColumnsValuesQuerySerializer,
    ResultColumnValuesResponseSerializer,
)
from model_hub.serializers.results_runs import StrictQuerySerializer
from model_hub.services.result_columns import (
    column_values,
    definitions,
    replace_columns,
)
from model_hub.services.results_catalog import ResultsReadError, scoped_dataset
from model_hub.services.results_grid import bound_response
from model_hub.services.results_selection import select_results
from model_hub.utils.json_parser import BoundedJSONParser
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods


class ResultColumnsAPI(APIView):
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, ResultsReadError):
            return Response(
                build_error_envelope(str(exc), status_code=exc.status),
                status=exc.status,
            )
        return super().handle_exception(exc)


class ResultColumnsView(ResultColumnsAPI):
    parser_classes = [BoundedJSONParser]

    @validated_request(
        query_serializer=StrictQuerySerializer,
        responses={200: ResultColumnsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_result_columns_read",
    )
    @primary_required
    def get(self, request, dataset_id):
        dataset = scoped_dataset(request, dataset_id)
        return GeneralMethods().success_response({"columns": definitions(dataset)})

    @validated_request(
        request_serializer=ResultColumnsRequestSerializer,
        responses={200: ResultColumnsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_result_columns_replace",
    )
    @primary_required
    def put(self, request, dataset_id):
        return GeneralMethods().success_response(
            replace_columns(
                request,
                dataset_id,
                request.validated_data["columns"],
            )
        )


class ResultColumnValuesView(ResultColumnsAPI):
    @validated_request(
        query_serializer=ResultColumnsValuesQuerySerializer,
        responses={
            200: ResultColumnValuesResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_result_column_values",
    )
    @primary_required
    def get(self, request, dataset_id):
        query = request.validated_query_data
        selection = select_results(request, dataset_id, query)
        defs = definitions(selection.dataset)
        draft = query.get("draft")
        if draft:
            defs = [d for d in defs if d["name"] != draft["name"]] + [draft]
        wanted = {v.strip() for v in query["columns"].split(",") if v.strip()}
        values = column_values(selection, defs, {"draft"} if draft else wanted)
        return GeneralMethods().success_response(bound_response(values))

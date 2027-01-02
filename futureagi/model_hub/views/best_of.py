"""Read options/snapshots and persist a Best-of stored-score selection."""

from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from model_hub.serializers.best_of import (
    BestOfCreatedResponseSerializer,
    BestOfOptionsSerializer,
    BestOfQuerySerializer,
    BestOfReadResponseSerializer,
    BestOfWriteSerializer,
)
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.services.best_of import create_result, options, population, read_result
from model_hub.services.results_catalog import ResultsReadError
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope


def _dataset(request, dataset_id):
    if getattr(request, "organization", None) is None:
        raise ResultsReadError("Dataset not found", 404)
    dataset = scoped_dataset_queryset(request).filter(id=dataset_id).first()
    if dataset is None:
        raise ResultsReadError("Dataset not found", 404)
    return dataset


class BestOfJSONParser(BoundedJSONParser):
    max_body_bytes = 512 * 1024


class DatasetBestOfView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [BestOfJSONParser]

    def get_permissions(self):
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    @validated_request(
        query_serializer=BestOfQuerySerializer,
        responses={200: BestOfReadResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_best_of_read",
        operation_description=(
            "Read stored-score options for runs, or a persisted result by id. "
            "Reads never execute an evaluator. Requires dataset/workspace access."
        ),
    )
    @primary_required
    def get(self, request, dataset_id):
        dataset = _dataset(request, dataset_id)
        query = request.validated_query_data
        if "id" in query:
            result = read_result(dataset, query["id"])
        else:
            selection = population(dataset, query["runs"], query.get("row_ids"))
            result = BestOfOptionsSerializer(
                options(dataset, selection, query.get("example_id"))
            ).data
        return Response({"status": True, "result": result})

    @validated_request(
        request_serializer=BestOfWriteSerializer,
        responses={201: BestOfCreatedResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_best_of_create",
        operation_description=(
            "Persist an outright-win comparison of stored scores for 2-8 runs. "
            "Ties are deterministic; shares include Wilson 95% intervals. "
            "Requires workspace write access. Only max_score mode is accepted; "
            "no evaluator or LLM is called."
        ),
    )
    @primary_required
    def post(self, request, dataset_id):
        dataset = _dataset(request, dataset_id)
        workspace = getattr(request, "workspace", None)
        if workspace is None or not request.user.can_write_to_workspace(workspace):
            return Response(
                build_error_envelope(
                    "Workspace write access required",
                    status_code=403,
                ),
                status=403,
            )
        data = request.validated_data
        selection = population(dataset, data["run_ids"], data.get("row_ids"))
        record = create_result(dataset, selection, data)
        return Response(
            {"status": True, "result": {"id": str(record.id), "status": "completed"}},
            status=201,
        )

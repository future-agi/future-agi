from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_version_table import (
    DatasetVersionTableQuerySerializer,
    DatasetVersionTableResponseSerializer,
)
from model_hub.services.dataset_version_table import (
    ComparisonUnavailable,
    SnapshotUnavailable,
    build_version_table,
    require_dataset_versioning,
)
from model_hub.utils.workspace_scope import scoped_dataset_version_queryset
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods


@require_dataset_versioning
@workspace_read_only
class DatasetVersionTableView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=DatasetVersionTableQuerySerializer,
        responses={
            200: DatasetVersionTableResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        operation_id="dataset_version_table_read",
    )
    def get(self, request, dataset_id, version_id):
        gm = GeneralMethods()
        version = (
            scoped_dataset_version_queryset(request)
            .filter(dataset_id=dataset_id, id=version_id)
            .select_related("dataset")
            .first()
        )
        if version is None:
            return gm.not_found("Dataset version not found")
        try:
            result = build_version_table(version, request.validated_query_data)
        except ComparisonUnavailable:
            return Response(
                build_error_envelope(
                    "Comparison version has no row snapshot",
                    status_code=409,
                ),
                status=409,
            )
        except SnapshotUnavailable:
            return Response(
                build_error_envelope(
                    "Dataset version has no row snapshot",
                    status_code=409,
                ),
                status=409,
            )
        return gm.success_response(result)

from django.db import DatabaseError, transaction
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    ModelHubErrorResponseSerializer,
)
from model_hub.serializers.dataset_collab_translate import (
    TranslationInfoResponseSerializer,
    TranslationQuerySerializer,
    TranslationRequestSerializer,
    TranslationResponseSerializer,
)
from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadDeadline,
    BoundedDatasetReadDeadlineExceeded,
    BoundedDatasetReadLimitExceeded,
)
from model_hub.services.dataset_collab_translate import (
    TranslationError,
    text_columns,
    translate,
    translation_info,
)
from model_hub.throttles import PlatformFeatureThrottle
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_dataset_queryset,
)
from model_hub.views.develop_dataset import (
    _request_column_queryset,
    _request_row_queryset,
)
from tfc.utils.api_contracts import validated_request

ERRORS = {
    **MODEL_HUB_ERROR_RESPONSES,
    **dict.fromkeys((413, 422, 429, 502, 503), ModelHubErrorResponseSerializer),
}


class TranslationThrottle(PlatformFeatureThrottle):
    scope = "dataset_translation"
    organization_rate = ("DATASET_TRANSLATE_ORG_THROTTLE_RATE", "60/min")
    user_rate = ("DATASET_TRANSLATE_USER_THROTTLE_RATE", "30/min")


class DatasetCollabTranslateView(APIView):
    permission_classes = [IsAuthenticated]
    # POST intentionally retains the authentication layer's workspace-write guard.

    def get_throttles(self):
        throttles = super().get_throttles()
        if self.request.method == "POST":
            throttles.append(TranslationThrottle())
        return throttles

    def dataset(self, request, dataset_id, *, lock=False, require_write=False):
        organization = request_organization(request)
        workspace = request_workspace(request)
        if not organization or not workspace:
            raise PermissionDenied("An authorized workspace is required.")
        queryset = scoped_dataset_queryset(request)
        if lock:
            queryset = queryset.select_for_update(of=("self",))
        dataset = queryset.filter(id=dataset_id).first()
        if dataset is None:
            raise TranslationError("Dataset not found", 404)
        if require_write:
            effective_workspace = dataset.workspace or workspace
            if not request.user.can_access_organization(dataset.organization) or (
                effective_workspace is None
                or not request.user.can_write_to_workspace(effective_workspace)
            ):
                raise PermissionDenied("Workspace write access required.")
        return dataset

    @validated_request(
        operation_id="dataset_translate_info",
        query_serializer=TranslationQuerySerializer,
        responses={200: TranslationInfoResponseSerializer, **ERRORS},
        reject_unknown_fields=True,
    )
    def get(self, request, dataset_id):
        deadline = BoundedDatasetReadDeadline.start()
        try:
            dataset = self.dataset(request, dataset_id)
            result = translation_info(
                dataset,
                text_columns(_request_column_queryset(request), dataset),
                _request_row_queryset(request, dataset),
                deadline=deadline,
                **request.validated_query_data,
            )
        except BoundedDatasetReadLimitExceeded as error:
            return Response({"status": False, "result": str(error)}, status=413)
        except (BoundedDatasetReadDeadlineExceeded, DatabaseError):
            return Response(
                {
                    "status": False,
                    "result": "Language statistics exceeded the read deadline.",
                },
                status=503,
            )
        except TranslationError as error:
            return Response(
                {"status": False, "result": str(error)}, status=error.status
            )
        return Response({"status": True, "result": result})

    @validated_request(
        operation_id="dataset_translate",
        request_serializer=TranslationRequestSerializer,
        responses={200: TranslationResponseSerializer, **ERRORS},
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id):
        try:
            # Serialize cache misses for a dataset: retries cannot invoke the
            # provider concurrently for the same source/target. No source writes.
            with transaction.atomic():
                dataset = self.dataset(
                    request, dataset_id, lock=True, require_write=True
                )
                data = request.validated_data
                row = (
                    _request_row_queryset(request, dataset)
                    .filter(id=data.get("row_id"))
                    .first()
                )
                if row is None:
                    raise TranslationError("Row not found", 404)
                result = translate(
                    dataset,
                    row,
                    text_columns(_request_column_queryset(request), dataset),
                    data,
                )
        except TranslationError as error:
            return Response(
                {"status": False, "result": str(error)}, status=error.status
            )
        return Response({"status": True, "result": result})

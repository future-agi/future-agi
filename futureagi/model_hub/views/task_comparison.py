"""Authenticated task comparison, review and cross-dataset matching routes."""

from django.db import transaction
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers import task_comparison as contracts
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.services.results_grid import bound_response
from model_hub.services.results_match import results_match
from model_hub.services.task_comparison import task_compare
from model_hub.services.task_reviews import (
    review_row_id,
    review_scope,
    review_state,
    write_review,
)
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request


def success(serializer, payload):
    payload = {"status": True, "result": serializer(payload).data}
    return Response(bound_response(payload))


class TaskCompareView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=contracts.TaskQuerySerializer,
        responses={200: contracts.TaskResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="dataset_task_compare",
    )
    @primary_required
    def get(self, request, dataset_id):
        return success(
            contracts.TaskResultSerializer,
            task_compare(
                request,
                dataset_id,
                request.validated_query_data,
            ),
        )


class TaskReviewView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    @validated_request(
        query_serializer=contracts.ReviewQuerySerializer,
        responses={
            200: contracts.ReviewResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_task_review_read",
    )
    @primary_required
    def get(self, request, dataset_id):
        query = request.validated_query_data
        row_id = review_row_id(request, dataset_id, query["row"])
        dataset, total = review_scope(request, dataset_id, row_id, query["runs"])
        return success(
            contracts.ReviewResultSerializer,
            review_state(
                dataset,
                row_id,
                query["runs"],
                request.user,
                total,
                getattr(request, "workspace", None),
            ),
        )

    @validated_request(
        request_serializer=contracts.ReviewWriteSerializer,
        responses={
            200: contracts.ReviewResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_task_review_write",
    )
    @primary_required
    def post(self, request, dataset_id):
        data = request.validated_data
        data = {
            **data,
            "row_id": review_row_id(request, dataset_id, data["row_id"]),
        }
        with transaction.atomic():
            # Scope and lock before creation: no lost first-write updates.
            scoped_dataset_queryset(request).select_for_update(
                of=("self",),
            ).filter(pk=dataset_id).first()
            dataset, total = review_scope(
                request,
                dataset_id,
                data["row_id"],
                data["run_ids"],
            )
            workspace = getattr(request, "workspace", None)
            if workspace is None or not request.user.can_write_to_workspace(workspace):
                raise PermissionDenied("Workspace write access required")
            write_review(dataset, data, request.user)
            return success(
                contracts.ReviewResultSerializer,
                review_state(
                    dataset,
                    data["row_id"],
                    data["run_ids"],
                    request.user,
                    total,
                    workspace,
                ),
            )


class ResultsMatchView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=contracts.MatchQuerySerializer,
        responses={200: contracts.MatchResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        operation_id="results_match",
    )
    @primary_required
    def get(self, request):
        return success(
            contracts.MatchResultSerializer,
            results_match(
                request,
                request.validated_query_data,
            ),
        )

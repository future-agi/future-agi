"""API view for promoting a dataset preview evaluation to a leaderboard-ranked ExperimentRun."""

from typing import Any
from uuid import UUID

from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_preview_promote import (
    DatasetPreviewPromoteProgressQuerySerializer,
    DatasetPreviewPromoteRequestSerializer,
    DatasetPreviewPromoteResponseSerializer,
    DatasetPreviewPromoteResultSerializer,
)
from model_hub.services.dataset_preview_promote import (
    DatasetPreviewPromoteError,
    promote_dataset_preview_to_experiment_run,
    promoted_run,
    promotion_result,
)
from model_hub.services.dataset_share import access_view, require_permission
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


class DatasetPreviewPromoteRunView(APIView):
    """Create and execute a persisted ExperimentRun from a dataset preview configuration."""

    permission_classes = [IsAuthenticated]
    parser_classes = [BoundedJSONParser]

    @validated_request(
        request_serializer=DatasetPreviewPromoteRequestSerializer,
        responses={
            200: DatasetPreviewPromoteResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            402: MODEL_HUB_ERROR_RESPONSES[400],
            503: MODEL_HUB_ERROR_RESPONSES[500],
        },
        reject_unknown_fields=True,
        operation_id="dataset_preview_promote_experiment_run",
        operation_description=(
            "Promote a local dataset preview evaluation into a persisted, "
            "leaderboard-rankable ExperimentRun on the dataset. Snapshots or "
            "reuses a DatasetVersion, pins the evaluator template version and queues "
            "a job that scores every dataset row (never copying local preview "
            "scores) and finalizes the run so GET /model-hub/leaderboards/ ranks "
            "it. The answer is the queued run; GET this path with run_id for its "
            "progress. Sending the run_id of a stalled run queues its job again."
        ),
    )
    @primary_required
    def post(self, request: Request, dataset_id: UUID) -> Any:
        if getattr(request, "organization", None) is None:
            return _gm.not_found("Dataset not found")
        workspace = getattr(request, "workspace", None)
        if workspace is None or not request.user.can_write_to_workspace(workspace):  # type: ignore[union-attr]
            return Response(
                build_error_envelope(
                    "Workspace write access required", status_code=403
                ),
                status=403,
            )

        dataset = (
            scoped_dataset_queryset(request)
            .filter(id=dataset_id, deleted=False)
            .first()
        )
        if dataset is None:
            return _gm.not_found("Dataset not found")

        require_permission(access_view(request, dataset), "run")

        data = request.validated_data
        try:
            result = promote_dataset_preview_to_experiment_run(
                dataset=dataset,
                user=request.user,
                name=data.get("name") or "",
                eval_template_id=data.get("eval_template_id"),
                custom_eval_config_id=data.get("custom_eval_config_id"),
                dataset_version_id=data.get("dataset_version_id"),
                column_mapping=data.get("column_mapping") or {},
                row_ids=data.get("row_ids"),
                run_id=data.get("run_id"),
            )
        except DatasetPreviewPromoteError as exc:
            if exc.response is not None:
                return exc.response
            if exc.status_code == 404:
                return _gm.not_found(str(exc))
            if exc.status_code in (403, 409, 503):
                return Response(
                    build_error_envelope(str(exc), status_code=exc.status_code),
                    status=exc.status_code,
                )
            return _gm.bad_request(str(exc))

        return _gm.success_response(DatasetPreviewPromoteResultSerializer(result).data)

    @validated_request(
        query_serializer=DatasetPreviewPromoteProgressQuerySerializer,
        responses={
            200: DatasetPreviewPromoteResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_preview_promote_progress",
        operation_description="Read a promoted run and how many rows it has scored.",
    )
    @primary_required
    def get(self, request: Request, dataset_id: UUID) -> Any:
        dataset = (
            scoped_dataset_queryset(request, enforce_access=True)
            .filter(id=dataset_id, deleted=False)
            .first()
        )
        run = (
            promoted_run(dataset, request.validated_query_data["run_id"])
            if dataset is not None
            else None
        )
        if run is None:
            return _gm.not_found("Ranked run not found")
        return _gm.success_response(
            DatasetPreviewPromoteResultSerializer(promotion_result(run)).data
        )

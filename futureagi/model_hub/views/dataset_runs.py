"""A dataset's baseline pin (SRV-4)."""

from uuid import UUID

from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_runs import (
    DatasetBaselinePinRequestSerializer,
    DatasetBaselineResponseSerializer,
    DatasetBaselineSerializer,
)
from model_hub.services.dataset_runs import (
    BaselineRunNotEligible,
    BaselineRunNotFound,
    baseline_payload,
    get_baseline,
    pin_baseline,
    unpin_baseline,
)
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


def _dataset(request: Request, dataset_id: UUID):
    if getattr(request, "organization", None) is None:
        return None
    return scoped_dataset_queryset(request).filter(id=dataset_id).first()


def _write_denied(request: Request) -> Response | None:
    if getattr(request, "organization", None) is None:
        return _gm.not_found("Dataset not found")
    workspace = getattr(request, "workspace", None)
    if workspace is None or not request.user.can_write_to_workspace(workspace):
        return Response(
            build_error_envelope("Workspace write access required", status_code=403),
            status=403,
        )
    return None


class DatasetBaselineJSONParser(BoundedJSONParser):
    max_body_bytes = 4096


class DatasetBaselineView(APIView):
    """Read, pin or unpin the run a dataset's comparisons and gates default to."""

    permission_classes = [IsAuthenticated]
    parser_classes = [DatasetBaselineJSONParser]

    @validated_request(
        responses={
            200: DatasetBaselineResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        operation_id="dataset_baseline_read",
        operation_description="Read the dataset's baseline pin: baseline_run_id, its label, pinned_by and pinned_at, all null when no run is pinned or the pinned run (or its version) was deleted. This is what futureagi run --gate baseline compares against. Readable by viewers and API keys. A dataset outside the caller's organization or workspace, or deleted, is a 404. Performs no writes.",
    )
    @primary_required
    def get(self, request: Request, dataset_id: UUID) -> Response:
        dataset = _dataset(request, dataset_id)
        if dataset is None:
            return _gm.not_found("Dataset not found")
        return _gm.success_response(
            DatasetBaselineSerializer(baseline_payload(get_baseline(dataset))).data
        )

    @validated_request(
        request_serializer=DatasetBaselinePinRequestSerializer,
        responses={
            200: DatasetBaselineResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_baseline_pin",
        operation_description="Pin run_id as the dataset's baseline, replacing any earlier pin; pinning the same run again is a no-op that refreshes pinned_by and pinned_at. The run must be on this dataset, not deleted, on a version that is not deleted (else 404), finished as completed or partial, and not marked non_final (else 409). Requires workspace write access. A dataset outside the caller's organization or workspace, or deleted, is a 404.",
    )
    @primary_required
    def put(self, request: Request, dataset_id: UUID) -> Response:
        denied = _write_denied(request)
        if denied is not None:
            return denied
        dataset = _dataset(request, dataset_id)
        if dataset is None:
            return _gm.not_found("Dataset not found")
        try:
            pin = pin_baseline(
                dataset,
                run_id=request.validated_data["run_id"],
                user=request.user,
            )
        except BaselineRunNotFound as exc:
            return _gm.not_found(str(exc))
        except BaselineRunNotEligible as exc:
            return Response(build_error_envelope(str(exc), status_code=409), status=409)
        return _gm.success_response(
            DatasetBaselineSerializer(baseline_payload(pin)).data
        )

    @validated_request(
        responses={
            200: DatasetBaselineResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        operation_id="dataset_baseline_unpin",
        operation_description="Remove the dataset's baseline pin; idempotent, so a dataset with no pin also returns baseline_run_id null. Comparisons and gates then name their baseline run explicitly. Requires workspace write access. A dataset outside the caller's organization or workspace, or deleted, is a 404.",
    )
    @primary_required
    def delete(self, request: Request, dataset_id: UUID) -> Response:
        denied = _write_denied(request)
        if denied is not None:
            return denied
        dataset = _dataset(request, dataset_id)
        if dataset is None:
            return _gm.not_found("Dataset not found")
        unpin_baseline(dataset)
        return _gm.success_response(
            DatasetBaselineSerializer(baseline_payload(None)).data
        )

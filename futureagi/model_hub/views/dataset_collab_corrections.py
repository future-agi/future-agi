"""Tenant-scoped proposals; only the dataset owner can apply or dismiss them."""

from django.db import transaction
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.dataset_collab_corrections import DatasetCorrection
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.serializers.dataset_collab_corrections import (
    CorrectionCreateSerializer,
    CorrectionErrorSerializer,
    CorrectionListResponseSerializer,
    CorrectionPatchSerializer,
    CorrectionQuerySerializer,
    CorrectionResponseSerializer,
    CorrectionSerializer,
)
from model_hub.services.dataset_version_save import (
    SaveError,
    save_version,
    source_version,
)
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_dataset_queryset,
)
from tfc.constants.levels import Level
from tfc.permissions.utils import get_effective_workspace_level
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request


def invalid(errors):
    details = errors
    while isinstance(errors, (dict, list, tuple)):
        errors = next(iter(errors.values())) if isinstance(errors, dict) else errors[0]
    return Response(
        {"status": False, "result": str(errors), "details": details}, status=400
    )


def _scope(request):
    organization = request_organization(request)
    workspace = request_workspace(request)
    if (
        not organization
        or not workspace
        or workspace.organization_id != organization.id
    ):
        raise PermissionDenied("An active organization and workspace are required.")
    level = get_effective_workspace_level(request.user, workspace.id)
    if level is None or level < Level.VIEWER:
        raise PermissionDenied("Workspace access required.")
    return organization, workspace, level


def _datasets(request):
    _scope(request)
    return scoped_dataset_queryset(request)


class CorrectionError(APIException):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status_code = status


class CorrectionJSONParser(BoundedJSONParser):
    max_body_bytes = 512 * 1024


def record(correction, cell):
    current = cell.value if cell else None
    live = (
        cell is not None
        and not correction.row.deleted
        and not correction.column.deleted
    )
    return CorrectionSerializer(
        {
            "id": correction.id,
            "dataset_id": correction.dataset_id,
            "row_id": correction.row_id,
            "row_label": f"Row {correction.row.order + 1}",
            "column_id": correction.column_id,
            "column_name": correction.column.name,
            "reviewer": {
                "id": correction.reviewer_id,
                "name": correction.reviewer.name
                if correction.reviewer
                else "Former member",
            },
            "before": correction.before,
            "after": correction.after,
            "current": current,
            "reason": correction.reason,
            "source": correction.source,
            "status": correction.status,
            "stale": not live or current not in (correction.before, correction.after),
            "in_dataset": live and current == correction.after,
            "applied_version": correction.applied_number,
            "created_at": correction.created_at,
            "updated_at": correction.updated_at,
        }
    ).data


def success(result, status=200):
    return Response({"status": True, "result": result}, status=status)


class CorrectionView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [CorrectionJSONParser]

    def load(self, dataset_id, lock=False):
        _, self.workspace, _ = _scope(self.request)
        datasets = _datasets(self.request)
        if lock:
            datasets = datasets.select_for_update(of=("self",))
        self.dataset = datasets.filter(id=dataset_id).first()
        if self.dataset is None:
            raise CorrectionError("Dataset not found", 404)
        self.can_apply = (
            self.dataset.user_id == self.request.user.id
            and self.request.user.can_write_to_workspace(self.workspace)
        )

    def handle_exception(self, exc):
        if isinstance(exc, (CorrectionError, PermissionDenied, NotFound)):
            return Response(
                {"status": False, "result": str(exc.detail)}, status=exc.status_code
            )
        if isinstance(exc, SaveError):
            return Response(
                {"status": False, "result": str(exc.message)}, status=exc.status
            )
        return super().handle_exception(exc)

    def corrections(self):
        return DatasetCorrection.objects.filter(dataset=self.dataset).select_related(
            "row", "column", "reviewer"
        )

    def cell(self, row_id, column_id):
        # Lock in the same order as save_version: dataset, rows, then cells.
        row = (
            Row.no_workspace_objects.select_for_update()
            .filter(dataset=self.dataset, id=row_id)
            .first()
        )
        column = Column.no_workspace_objects.filter(
            dataset=self.dataset, id=column_id
        ).first()
        if row is None or column is None:
            raise CorrectionError("Cell not found", 404)
        if column.source != "OTHERS":
            raise CorrectionError("Only dataset input columns can be corrected.")
        cell = (
            Cell.no_workspace_objects.select_for_update()
            .filter(row=row, column=column)
            .first()
        )
        if cell is None:
            raise CorrectionError("Cell not found", 404)
        return cell

    def source(self, data, row_id):
        if not data:
            return {}
        queue = AnnotationQueue.no_workspace_objects.filter(
            id=data["queue_id"],
            organization=self.dataset.organization,
            workspace=self.workspace,
        ).first()
        if queue is None or queue.dataset_id != self.dataset.id:
            raise CorrectionError("Review not found", 404)
        result = {"queue_id": str(queue.id), "queue_name": queue.name}
        if data.get("item_id"):
            if not QueueItem.no_workspace_objects.filter(
                id=data["item_id"], queue=queue, dataset_row_id=row_id
            ).exists():
                raise CorrectionError("Review item not found", 404)
            result["item_id"] = str(data["item_id"])
        return result


class DatasetCorrectionsView(CorrectionView):
    # A proposal is not a cell write. Readers may suggest; decisions require edit
    # access at the shared ACL boundary and dataset ownership in the handler.
    dataset_permissions = {"get": "view", "post": "view"}

    @validated_request(
        query_serializer=CorrectionQuerySerializer,
        responses={
            200: CorrectionListResponseSerializer,
            400: CorrectionErrorSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="dataset_corrections_list",
    )
    @primary_required
    def get(self, request, dataset_id):
        self.load(dataset_id)
        query = request.validated_query_data
        corrections = self.corrections()
        if "status" in query:
            corrections = corrections.filter(status=query["status"])
        if "queue_id" in query:
            corrections = corrections.filter(source__queue_id=str(query["queue_id"]))
        total = corrections.count()
        page, size = query["page"], query["page_size"]
        items = list(corrections[page * size : (page + 1) * size])
        cells = {
            (c.row_id, c.column_id): c
            for c in Cell.no_workspace_objects.filter(
                row_id__in=[c.row_id for c in items],
                row__dataset=self.dataset,
                column_id__in=[c.column_id for c in items],
            )
        }
        return success(
            {
                "corrections": [
                    record(c, cells.get((c.row_id, c.column_id))) for c in items
                ],
                "can_apply": self.can_apply,
                "total": total,
                "page": page,
                "page_size": size,
                "has_more": (page + 1) * size < total,
            }
        )

    @validated_request(
        request_serializer=CorrectionCreateSerializer,
        responses={201: CorrectionResponseSerializer, 400: CorrectionErrorSerializer},
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="dataset_corrections_create",
    )
    @primary_required
    @transaction.atomic
    def post(self, request, dataset_id):
        self.load(dataset_id, lock=True)
        data = request.validated_data
        cell = self.cell(data["row_id"], data["column_id"])
        if cell.value == data["value"]:
            raise CorrectionError("The proposed value is already in the dataset.")
        correction = DatasetCorrection.objects.create(
            dataset=self.dataset,
            row=cell.row,
            column=cell.column,
            reviewer=request.user,
            before=cell.value,
            after=data["value"],
            reason=data["reason"],
            source=self.source(data.get("source"), cell.row_id),
        )
        return success(record(correction, cell), 201)


class DatasetCorrectionView(CorrectionView):
    @validated_request(
        request_serializer=CorrectionPatchSerializer,
        responses={
            200: CorrectionResponseSerializer,
            400: CorrectionErrorSerializer,
            409: CorrectionErrorSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=invalid,
        operation_id="dataset_corrections_decide",
    )
    @primary_required
    @transaction.atomic
    def patch(self, request, dataset_id, correction_id):
        self.load(dataset_id, lock=True)
        correction = (
            self.corrections()
            .select_for_update(of=("self",))
            .filter(id=correction_id)
            .first()
        )
        if correction is None:
            raise CorrectionError("Correction not found", 404)
        if not self.can_apply:
            raise CorrectionError("Only the dataset owner can decide corrections.", 403)
        decision = request.validated_data["status"]
        if correction.status != "suggested":
            if correction.status != decision:
                raise CorrectionError("This correction has already been decided.", 409)
            cell = Cell.no_workspace_objects.filter(
                row=correction.row, column=correction.column
            ).first()
            return success(record(correction, cell))
        # Dismissal resolves a proposal, not its target: deleted targets remain
        # listed as stale and must still be dismissible by the scoped owner.
        cell = Cell.no_workspace_objects.filter(
            row=correction.row, column=correction.column
        ).first()
        if decision == "applied":
            cell = self.cell(correction.row_id, correction.column_id)
            if cell.value not in (correction.before, correction.after):
                raise CorrectionError("The row changed since this was suggested.", 409)
            latest = (
                DatasetVersion.no_workspace_objects.filter(dataset=self.dataset)
                .order_by("-created_at", "-id")
                .first()
            )
            version, _ = save_version(
                request,
                self.dataset.id,
                {
                    "base_version_id": latest.id if latest else None,
                    "description": f"Correction by {correction.reviewer.name if correction.reviewer else 'Former member'}: {correction.reason}",
                    "operations": [
                        {
                            "op": "update_cell",
                            "row_id": str(correction.row_id),
                            "column_id": str(correction.column_id),
                            "value": correction.after,
                            "source": {
                                "kind": "review_correction",
                                "correction_id": str(correction.id),
                                "reviewer_id": str(correction.reviewer_id)
                                if correction.reviewer_id
                                else None,
                                "reason": correction.reason,
                            },
                        }
                    ],
                },
            )
            correction.applied_version = version
            correction.applied_number = source_version(self.dataset, version.id).number
            cell.refresh_from_db()
            if cell.value != correction.after:
                raise CorrectionError(
                    "The dataset schema would change the proposed value.", 409
                )
        correction.status = decision
        correction.decided_by = request.user
        correction.save(
            update_fields=[
                "status",
                "decided_by",
                "applied_version",
                "applied_number",
                "updated_at",
            ]
        )
        return success(record(correction, cell))

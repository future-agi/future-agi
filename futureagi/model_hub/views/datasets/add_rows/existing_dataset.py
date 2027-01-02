import json
import traceback
import uuid

import structlog
from django.db import transaction
from django.db.models import Q
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentDatasetTable
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    DatasetAddRowsFromExistingRequestSerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    DatasetRowsImportedResponseSerializer,
)
from model_hub.services.column_state_reconciler import sanitize_copied_cell_status
from model_hub.services.dataset_append_lock import (
    live_rows_in_batches,
    lock_dataset_for_append,
)
from model_hub.services.dataset_row_state import shown_rows
from model_hub.services.dataset_schema import copied_rows_refusal
from model_hub.services.dataset_updated_time import mark_dataset_updated
from model_hub.utils.workspace_scope import request_organization
from model_hub.views.utils.dataset_limit import dataset_row_add_refusal
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import no_workspace_q
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

try:
    from ee.usage.utils.usage_entries import (
        ROW_LIMIT_REACHED_MESSAGE,
        log_and_deduct_cost_for_resource_request,
    )
except ImportError:
    ROW_LIMIT_REACHED_MESSAGE = None
    log_and_deduct_cost_for_resource_request = None

logger = structlog.get_logger(__name__)


def _request_organization(request):
    return request_organization(request)


def _request_workspace_filter(request, field_name="workspace"):
    workspace = getattr(request, "workspace", None)
    if not workspace:
        # Every workspace for an organization Admin or Owner, else none.
        return no_workspace_q(request)

    if getattr(workspace, "is_default", False):
        return (
            Q(**{field_name: workspace})
            | Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization_id": workspace.organization_id,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )

    return Q(**{field_name: workspace})


def _request_dataset_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return Dataset.objects.none()
    return Dataset.objects.filter(
        _request_workspace_filter(request),
        organization=organization,
        deleted=False,
    )


class AddRowsFromExistingView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DatasetAddRowsFromExistingRequestSerializer,
        responses={
            200: DatasetRowsImportedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            data = request.validated_data
            source_dataset_id = data.get("source_dataset_id")
            column_mapping = data.get("column_mapping")
            num_rows = data.get("num_rows")

            if source_dataset_id == dataset_id:
                return self._gm.bad_request(
                    get_error_message("SOURCE_TARGET_DATASET_ARE_SAME")
                )

            if not source_dataset_id or not column_mapping:
                return self._gm.bad_request(
                    get_error_message("MISSING_SOURCE_DATASET_ID_AND_COLUMN_MAPPINGS")
                )

            # Validate at least one mapping is provided
            if len(column_mapping) == 0:
                return self._gm.bad_request("At least one column mapping is required")

            # Validate no duplicate target columns in mapping
            target_ids = list(column_mapping.values())
            if len(target_ids) != len(set(target_ids)):
                return self._gm.bad_request("Duplicate target columns in mapping")

            target_dataset = (
                _request_dataset_queryset(request).filter(id=dataset_id).first()
            )
            if not target_dataset:
                return self._gm.not_found("Target dataset not found")
            source_dataset = None

            try:
                source_dataset = _request_dataset_queryset(request).get(
                    id=source_dataset_id
                )
            except Dataset.DoesNotExist:
                try:
                    experiment_table = (
                        ExperimentDatasetTable.objects.filter(
                            _request_workspace_filter(
                                request,
                                "experiment__dataset__workspace",
                            ),
                            id=source_dataset_id,
                            deleted=False,
                            experiment__dataset__organization=_request_organization(
                                request
                            ),
                        )
                        .select_related("experiment__dataset")
                        .get()
                    )

                    experiment = experiment_table.experiment
                    source_dataset = experiment.dataset if experiment else None

                    if not source_dataset:
                        return self._gm.bad_request(
                            "Source experiment dataset not found or has no associated dataset"
                        )

                except ExperimentDatasetTable.DoesNotExist:
                    return self._gm.bad_request("Source dataset not found")

            try:
                source_column_ids = [
                    uuid.UUID(str(column_id)) for column_id in column_mapping.keys()
                ]
            except ValueError:
                return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))
            target_column_ids = list(column_mapping.values())
            if Column.objects.filter(
                id__in=source_column_ids,
                dataset=source_dataset,
                deleted=False,
            ).count() != len(source_column_ids):
                return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))
            target_names = dict(
                Column.objects.filter(
                    id__in=target_column_ids,
                    dataset=target_dataset,
                    deleted=False,
                ).values_list("id", "name")
            )
            if len(target_names) != len(target_column_ids):
                return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))

            # The rows the source's grid shows: a copy keeps no row status, so an
            # archived row would come back as a live one.
            source_rows = shown_rows(
                Row.objects.filter(dataset=source_dataset, deleted=False)
            ).order_by("order", "id")

            schema_refusal = copied_rows_refusal(
                target_dataset,
                # The rows copied below: all of them, or the first num_rows.
                source_rows[:num_rows],
                {
                    str(source_id): target_names[target_id]
                    for source_id, target_id in column_mapping.items()
                },
            )
            if schema_refusal is not None:
                return schema_refusal

            # --- Row Limit Check Start ---

            existing_rows_count = Row.objects.filter(
                dataset=target_dataset, deleted=False
            ).count()
            # Without num_rows every source row is imported; with it, only the
            # first num_rows by order.
            source_row_ids = list(source_rows.values_list("id", flat=True)[:num_rows])
            new_rows_count = len(source_row_ids)
            if log_and_deduct_cost_for_resource_request is not None:
                organization = _request_organization(request)
                if organization is None:
                    return self._gm.forbidden_response(
                        "Organization context is required."
                    )
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": new_rows_count + existing_rows_count},
                    workspace=request.workspace,
                )
                row_refusal = dataset_row_add_refusal(
                    call_log_row, ROW_LIMIT_REACHED_MESSAGE
                )
                if row_refusal is not None:
                    return row_refusal
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()
            # --- Row Limit Check End ---

            missing_columns = Column.objects.filter(
                dataset=target_dataset, deleted=False
            ).exclude(id__in=column_mapping.values())

            with transaction.atomic():
                target_dataset = lock_dataset_for_append(
                    _request_dataset_queryset(request), dataset_id
                )
                if not target_dataset:
                    return self._gm.not_found("Target dataset not found")

                # Get max order of target dataset to append rows at the end
                last_row = (
                    Row.all_objects.filter(dataset=target_dataset)
                    .order_by("-order")
                    .first()
                )
                if last_row:
                    max_order = last_row.order
                else:
                    max_order = -1

                # Copy rows and cells in batches
                current_order = max_order + 1

                for batch_row_ids, batch_cells in live_rows_in_batches(
                    source_rows, source_row_ids
                ):
                    new_rows = []
                    new_cells = []
                    row_id_mapping = {}

                    # Create new rows
                    for source_row_id in batch_row_ids:
                        new_row_id = uuid.uuid4()
                        row_id_mapping[source_row_id] = new_row_id
                        new_rows.append(
                            Row(
                                id=new_row_id,
                                dataset=target_dataset,
                                order=current_order,
                            )
                        )
                        current_order += 1

                    # Bulk create rows
                    Row.objects.bulk_create(new_rows)

                    # Create new cells
                    for cell in batch_cells:
                        if (
                            cell.row_id in row_id_mapping
                            and str(cell.column.id) in column_mapping
                        ):
                            new_cells.append(
                                Cell(
                                    id=uuid.uuid4(),
                                    dataset=target_dataset,
                                    column_id=column_mapping[str(cell.column.id)],
                                    row_id=row_id_mapping[cell.row_id],
                                    value=cell.value,
                                    value_infos=(
                                        cell.value_infos
                                        if cell.value_infos
                                        else json.dumps({})
                                    ),
                                    status=sanitize_copied_cell_status(cell.status),
                                )
                            )

                    for missing_column in missing_columns:
                        for new_row in new_rows:
                            new_cells.append(
                                Cell(
                                    id=uuid.uuid4(),
                                    dataset=target_dataset,
                                    column_id=missing_column.id,
                                    row_id=new_row.id,
                                    value="",
                                )
                            )

                    # Bulk create cells
                    if new_cells:
                        Cell.objects.bulk_create(new_cells)

            mark_dataset_updated(target_dataset.pk)
            return self._gm.success_response(
                {
                    "message": "Rows Imported successfully",
                    "rows_added": current_order - max_order - 1,
                }
            )

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in importing rows from existing dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_IMPORT_ROWS_IN_EXISTING_DATASET")
            )

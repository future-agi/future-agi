import json
import re
import traceback
import uuid
from decimal import Decimal

import structlog
from django.db.models import Q
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.choices import DataTypeChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentDatasetTable
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    DatasetAddRowsFromExistingRequestSerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    DatasetRowsImportedResponseSerializer,
)
from model_hub.views.utils.dataset_limit import dataset_row_add_refusal
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.utils.api_contracts import validated_request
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


def _lossless_numeric_copy(value):
    """Check numeric cross-type copies without converting the stored value."""
    if value is None or value == "":
        return True
    # The integer grid uses parseInt: exponent notation and fractional digits
    # can display a different number even when Decimal considers it integral.
    text = value.strip()
    if not re.fullmatch(r"[+-]?[0-9]+(?:\.0+)?", text):
        return False
    # Stay within JavaScript's safe integer range; do not round via float().
    return Decimal(text).copy_abs() <= 2**53 - 1


def _request_organization(request):
    return getattr(request, "organization", None) or request.user.organization


def _request_workspace_filter(request, field_name="workspace"):
    workspace = getattr(request, "workspace", None)
    if not workspace:
        try:
            from tfc.utils.workspace_scope import empty_workspace_filter

            from tfc.middleware.workspace_context import workspace_scope_is_empty
        except ImportError:
            from model_hub._compat.ext_symbols import workspace_scope_is_empty
            from model_hub._compat.workspace_scope import empty_workspace_filter
        from tfc.utils.base_viewset import no_workspace_q

        # An authenticated empty scope matches nothing; otherwise every
        # workspace for an organization Admin or Owner, else none.
        return (
            empty_workspace_filter()
            if workspace_scope_is_empty()
            else no_workspace_q(request)
        )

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
    return Dataset.objects.filter(
        _request_workspace_filter(request),
        organization=_request_organization(request),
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
            source_columns = Column.objects.filter(
                id__in=source_column_ids,
                dataset=source_dataset,
                deleted=False,
            ).in_bulk()
            if len(source_columns) != len(source_column_ids):
                return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))
            target_columns = Column.objects.filter(
                id__in=target_column_ids,
                dataset=target_dataset,
                deleted=False,
            ).in_bulk()
            if len(target_columns) != len(target_column_ids):
                return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))

            numeric_mappings = {}
            for source_id, target_id in zip(source_column_ids, target_column_ids):  # noqa: B905
                source_column = source_columns[source_id]
                target_column = target_columns[target_id]
                if source_column.data_type == target_column.data_type:
                    continue
                if {source_column.data_type, target_column.data_type} != {
                    DataTypeChoices.INTEGER.value,
                    DataTypeChoices.FLOAT.value,
                }:
                    return self._gm.bad_request(
                        f'Cannot copy column "{source_column.name}" '
                        f'({source_column.data_type}) to "{target_column.name}" '
                        f"({target_column.data_type}). Map it to a column of the "
                        "same type or convert the source column first."
                    )
                numeric_mappings[source_id] = target_column

            # Validate every copied cross-type value before quota or any writes,
            # including values beyond the first insertion batch. Same-type
            # copies retain their existing values and statuses unchanged.
            if numeric_mappings:
                source_cells = Cell.objects.filter(
                    row__dataset=source_dataset,
                    row__deleted=False,
                    deleted=False,
                    column_id__in=numeric_mappings,
                ).values_list("column_id", "value")
                for source_id, value in source_cells.iterator(chunk_size=1000):
                    if not _lossless_numeric_copy(value):
                        source_column = source_columns[source_id]
                        target_column = numeric_mappings[source_id]
                        return self._gm.bad_request(
                            f'Cannot copy column "{source_column.name}" '
                            f'({source_column.data_type}) to "{target_column.name}" '
                            f"({target_column.data_type}) without changing a value. "
                            "Map it to a column of the same type or convert the "
                            "source column first."
                        )

            # --- Row Limit Check Start ---

            existing_rows_count = Row.objects.filter(
                dataset=target_dataset, deleted=False
            ).count()
            new_rows_count = Row.objects.filter(
                dataset=source_dataset, deleted=False
            ).count()
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    getattr(request, "organization", None) or request.user.organization,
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
            source_rows = Row.objects.filter(
                dataset=source_dataset, deleted=False
            ).order_by("order")
            batch_size = 1000
            current_order = max_order + 1

            for i in range(0, source_rows.count(), batch_size):
                batch_rows = source_rows[i : i + batch_size]
                new_rows = []
                new_cells = []
                row_id_mapping = {}

                # Create new rows
                for row in batch_rows:
                    new_row_id = uuid.uuid4()
                    row_id_mapping[row.id] = new_row_id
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

                # Get cells for current batch of rows
                batch_cells = Cell.objects.filter(
                    row__in=batch_rows, deleted=False
                ).select_related("column")

                # Create new cells
                for cell in batch_cells:
                    if str(cell.column.id) in column_mapping:
                        new_cells.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=target_dataset,
                                column_id=column_mapping[str(cell.column.id)],
                                row_id=row_id_mapping[cell.row.id],
                                value=cell.value,
                                value_infos=(
                                    cell.value_infos
                                    if cell.value_infos
                                    else json.dumps({})
                                ),
                                status=cell.status,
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

            return self._gm.success_response(
                {
                    "message": "Rows Imported successfully",
                    "rows_added": source_rows.count(),
                }
            )

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in importing rows from existing dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_IMPORT_ROWS_IN_EXISTING_DATASET")
            )

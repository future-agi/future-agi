import traceback
import uuid

import structlog
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
)
from model_hub.serializers.develop_dataset import (
    DatasetSerializer,
    SyntheticDatasetConfigSerializer,
    SyntheticDatasetCreationSerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    SyntheticDatasetConfigResponseSerializer,
    SyntheticDatasetCreateStartedResponseSerializer,
    SyntheticDatasetUpdateResponseSerializer,
)
from model_hub.services.knowledge_base_scope import (
    KnowledgeBaseUnavailable,
    resolve_request_knowledge_base,
)
from model_hub.tasks.develop_dataset import (
    create_synthetic_dataset,
    generate_new_columns,
    generate_new_rows,
)
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from model_hub.views.utils.dataset_limit import (
    dataset_add_refusal,
    dataset_row_add_refusal,
)
from model_hub.views.utils.synthetic_data import determine_data_type_syn_data
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import DatasetLimitCheckFailedErrorSerializer
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.parse_errors import parse_serialized_errors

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


def _knowledge_base_refusal(gm, request, validated_data):
    """Return a 400 response if the selected knowledge base cannot be used.

    Runs before any usage charge, task or dataset change.
    """
    kb_id = validated_data.get("kb_id")
    if not kb_id:
        return None
    try:
        resolve_request_knowledge_base(kb_id, request)
    except KnowledgeBaseUnavailable:
        return gm.bad_request(get_error_message("KNOWLEDGE_BASE_NOT_FOUND"))
    return None


def _synthetic_credentials_refusal(gm, request, organization):
    """Return a structured 400 response when no synthetic LLM provider is configured.

    Runs before usage deductions, dataset creation, or task enqueue so callers
    receive an immediate actionable 4xx instead of an empty dataset that fails
    asynchronously with SyntheticDataCredentialsError.
    """
    try:
        from ee.agenthub.synthetic_data_agent.provider_resolver import (
            SyntheticDataCredentialsError,
            resolve_synthetic_llm_config,
        )
        from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (
            DEFAULT_SDA_MODEL_CONFIG,
        )
    except ImportError:
        return None

    workspace = getattr(request, "workspace", None)
    try:
        resolve_synthetic_llm_config(
            model_name=DEFAULT_SDA_MODEL_CONFIG.model_name,
            provider=DEFAULT_SDA_MODEL_CONFIG.provider,
            temperature=DEFAULT_SDA_MODEL_CONFIG.temperature,
            max_tokens=DEFAULT_SDA_MODEL_CONFIG.max_tokens,
            organization_id=str(organization.id) if organization else None,
            workspace_id=str(workspace.id) if workspace else None,
        )
    except SyntheticDataCredentialsError as exc:
        from rest_framework import status as drf_status

        return gm.custom_error_response(
            drf_status.HTTP_400_BAD_REQUEST,
            str(exc),
            code="SYNTHETIC_DATA_CREDENTIALS_REQUIRED",
        )
    return None


class CreateSyntheticDataset(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=SyntheticDatasetCreationSerializer,
        responses={
            200: SyntheticDatasetCreateStartedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            # Entitlement check: synthetic data feature
            try:
                try:
                    from ee.usage.services.entitlements import Entitlements
                except ImportError:
                    Entitlements = None

                org = (
                    getattr(request, "organization", None) or request.user.organization
                )
                if Entitlements is not None:
                    feat_check = Entitlements.check_feature(
                        str(org.id), "has_synthetic_data"
                    )
                    if not feat_check.allowed:
                        return self._gm.forbidden_response(feat_check.reason)
            except ImportError:
                pass

            validated_data = request.validated_data
            dataset_name = validated_data["dataset"]["name"]
            organization = _request_organization(request)

            # SyntheticDataAgent requires the ee module.
            try:
                from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (  # noqa: F401
                    SyntheticDataAgent,
                )
            except ImportError:
                return self._gm.forbidden_response(
                    "Synthetic data generation is not available on your plan."
                )

            if _request_dataset_queryset(request).filter(name=dataset_name).exists():
                return self._gm.bad_request(get_error_message("DATASET_EXIST_IN_ORG"))

            if len({col["name"] for col in validated_data["columns"]}) != len(
                validated_data["columns"]
            ):
                return self._gm.bad_request(get_error_message("DUPLICATE_COLUMN_NAME"))

            if validated_data["num_rows"] < 10:
                return self._gm.bad_request(get_error_message("10_ROWS_REQUIRED"))

            kb_refusal = _knowledge_base_refusal(self._gm, request, validated_data)
            if kb_refusal is not None:
                return kb_refusal

            cred_refusal = _synthetic_credentials_refusal(
                self._gm, request, organization
            )
            if cred_refusal is not None:
                return cred_refusal

            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row_entry = log_and_deduct_cost_for_resource_request(
                    organization=organization,
                    api_call_type=APICallTypeChoices.DATASET_ADD.value,
                    workspace=request.workspace,
                )
                refusal = dataset_add_refusal(call_log_row_entry)
                if refusal is not None:
                    return refusal
                call_log_row_entry.status = APICallStatusChoices.SUCCESS.value
                call_log_row_entry.save()

            # ------------------- Added Row Check -------------------
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": validated_data["num_rows"]},
                    workspace=request.workspace,
                )
                row_refusal = dataset_row_add_refusal(
                    call_log_row, ROW_LIMIT_REACHED_MESSAGE
                )
                if row_refusal is not None:
                    return row_refusal
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()
            # dataset = Dataset.objects.create(name=dataset_name)
            dataset_serializer = DatasetSerializer(
                data={
                    "id": str(uuid.uuid4()),
                    "name": dataset_name,
                    "organization": organization.id,
                    "model_type": "GenerativeLLM",
                    "user": request.user.id,
                }
            )

            if dataset_serializer.is_valid():
                try:
                    dataset = dataset_serializer.save(
                        workspace=getattr(request, "workspace", None)
                    )

                    # Store the validated_data for future editing
                    config_data = validated_data.copy()
                    if config_data.get("kb_id"):
                        config_data["kb_id"] = str(config_data["kb_id"])

                    dataset.synthetic_dataset_config = config_data
                    dataset.save()

                    column_order = []
                    column_config = {}

                    for column_data in validated_data["columns"]:
                        data_type = determine_data_type_syn_data(
                            column_data["data_type"]
                        )

                        column = Column.objects.create(
                            id=uuid.uuid4(),
                            name=column_data["name"],
                            data_type=data_type,
                            source=SourceChoices.OTHERS.value,
                            dataset=dataset,
                            status=StatusType.RUNNING.value,
                        )

                        column_order.append(str(column.id))
                        column_config[str(column.id)] = {
                            "is_visible": True,
                            "is_frozen": None,
                        }

                    dataset.column_order = column_order
                    dataset.column_config = column_config
                    dataset.save()

                    # cell_ids =
                    for i in range(validated_data["num_rows"]):
                        new_row = Row.objects.create(
                            id=uuid.uuid4(), dataset=dataset, order=i
                        )
                        for column in column_order:
                            Cell.objects.create(
                                id=uuid.uuid4(),
                                dataset=dataset,
                                column_id=column,
                                row=new_row,
                                value=None,
                                status=CellStatus.RUNNING.value,
                            )

                    # If no request_uuid provided, try to get it from the task manager
                    task_manager = SyntheticTaskManager()

                    request_uuid = task_manager.start_task(str(dataset.id))

                    try:
                        create_synthetic_dataset.delay(
                            validated_data=validated_data,
                            dataset_id=dataset.id,
                            organization_id=organization.id,
                            creating_synthetic_dataset=True,
                            request_uuid=request_uuid,
                        )

                    except Exception:
                        logger.exception(
                            f" ===== Error : {traceback.format_exc()} ===== "
                        )
                        from model_hub.tasks.develop_dataset import (
                            mark_synthetic_dataset_failed,
                        )

                        error_msg = get_error_message(
                            "FAILED_TO_CREATE_SYNTHETIC_DATASET"
                        )
                        mark_synthetic_dataset_failed(dataset.id, error_msg)
                        return self._gm.internal_server_error_response(error_msg)

                    return self._gm.success_response(
                        {
                            "message": "Dataset creation started successfully. Please check in some time",
                            "data": dataset_serializer.data,
                        }
                    )

                except Exception:
                    return self._gm.bad_request(
                        get_error_message("FAILED_TO_CREATE_SYNTHETIC_DATASET")
                    )

            return self._gm.bad_request(parse_serialized_errors(dataset_serializer))

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in creating synthetic dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_SYNTHETIC_DATASET")
            )


class GetSyntheticDatasetConfigView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "generation_mode",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                enum=["append"],
                required=False,
            )
        ],
        responses={
            200: SyntheticDatasetConfigResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, dataset_id, *args, **kwargs):
        try:
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            if request.query_params.get("generation_mode") == "append":
                from model_hub.services.row_generation import saved_generation_config

                return self._gm.success_response(
                    {
                        "message": "Row generation configuration",
                        "data": saved_generation_config(dataset) or {},
                    }
                )

            # Check if this is a synthetic dataset (has synthetic_dataset_config)
            if not dataset.synthetic_dataset_config:
                return self._gm.bad_request(
                    get_error_message("NOT_A_SYNTHETIC_DATASET")
                )

            return self._gm.success_response(
                {
                    "message": "Synthetic dataset configuration retrieved successfully",
                    "data": dataset.synthetic_dataset_config,
                }
            )

        except Exception as e:
            logger.exception(f"Error in getting synthetic dataset config: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_SYNTHETIC_DATASET_CONFIG")
            )


class UpdateSyntheticDatasetConfigView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=SyntheticDatasetConfigSerializer,
        responses={
            200: SyntheticDatasetUpdateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def put(self, request, dataset_id, *args, **kwargs):
        try:
            validated_data = request.validated_data
            if validated_data.get("generation_mode") == "append":
                from model_hub.views.datasets.add_rows.append_generation import (
                    append_generation_response,
                )

                return append_generation_response(request, dataset_id, regenerate=True)

            if len({col["name"] for col in validated_data["columns"]}) != len(
                validated_data["columns"]
            ):
                return self._gm.bad_request(get_error_message("DUPLICATE_COLUMN_NAME"))

            if validated_data["num_rows"] < 10:
                return self._gm.bad_request(get_error_message("10_ROWS_REQUIRED"))

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # Check if this is a synthetic dataset (has synthetic_dataset_config)
            if not dataset.synthetic_dataset_config:
                return self._gm.bad_request(
                    get_error_message("NOT_A_SYNTHETIC_DATASET")
                )

            kb_refusal = _knowledge_base_refusal(self._gm, request, validated_data)
            if kb_refusal is not None:
                return kb_refusal

            if validated_data.get("generation_mode") == "append_synthetic":
                return self._append_rows(request, dataset_id, validated_data)
            cred_refusal = _synthetic_credentials_refusal(
                self._gm, request, _request_organization(request)
            )
            if cred_refusal is not None:
                return cred_refusal
            task_manager = SyntheticTaskManager()

            if validated_data.get("regenerate"):
                # Add regenerate flag when regenerate is true
                task_manager.operation_regenerate_key(str(dataset_id), "add")

                # Re-running full generation: soft-delete existing structure and
                # recreate columns, rows, and cells atomically.
                with transaction.atomic():
                    now = timezone.now()
                    Cell.objects.filter(dataset=dataset, deleted=False).update(
                        deleted=True, deleted_at=now
                    )
                    Row.objects.filter(dataset=dataset, deleted=False).update(
                        deleted=True, deleted_at=now
                    )
                    Column.objects.filter(dataset=dataset, deleted=False).update(
                        deleted=True, deleted_at=now
                    )

                    column_order = []
                    column_config = {}
                    for column_data in validated_data["columns"]:
                        data_type = determine_data_type_syn_data(
                            column_data["data_type"]
                        )
                        column = Column.objects.create(
                            id=uuid.uuid4(),
                            name=column_data["name"],
                            data_type=data_type,
                            source=SourceChoices.OTHERS.value,
                            dataset=dataset,
                            status=StatusType.RUNNING.value,
                        )
                        column_order.append(str(column.id))
                        column_config[str(column.id)] = {
                            "is_visible": True,
                            "is_frozen": None,
                        }

                    dataset.column_order = column_order
                    dataset.column_config = column_config

                    for i in range(validated_data["num_rows"]):
                        new_row = Row.objects.create(
                            id=uuid.uuid4(), dataset=dataset, order=i
                        )
                        for col_id in column_order:
                            Cell.objects.create(
                                id=uuid.uuid4(),
                                dataset=dataset,
                                column_id=col_id,
                                row=new_row,
                                value=None,
                                status=CellStatus.RUNNING.value,
                            )

                    config_data = dict(validated_data)
                    if config_data.get("kb_id"):
                        config_data["kb_id"] = str(config_data["kb_id"])
                    dataset.synthetic_dataset_config = config_data
                    dataset.save()

                request_uuid = task_manager.start_task(str(dataset.id))
                create_synthetic_dataset.delay(
                    validated_data=validated_data,
                    dataset_id=dataset.id,
                    organization_id=(
                        getattr(request, "organization", None)
                        or request.user.organization
                    ).id,
                    creating_synthetic_dataset=True,
                    request_uuid=request_uuid,
                )
                return self._gm.success_response(
                    {
                        "message": "Synthetic dataset configuration updated successfully. Data generation started.",
                        "data": {
                            "dataset_id": str(dataset.id),
                            "dataset_name": dataset.name,
                        },
                    }
                )

            else:
                # Remove regenerate flag when regenerate is false or not present
                task_manager.operation_regenerate_key(str(dataset_id), "remove")

            new_dataset_name = validated_data["dataset"]["name"]
            if (
                new_dataset_name != dataset.name
                and _request_dataset_queryset(request)
                .filter(name=new_dataset_name)
                .exclude(id=dataset.id)
                .exists()
            ):
                return self._gm.bad_request(get_error_message("DATASET_EXIST_IN_ORG"))

            # Handle row limit before mutating dataset name, columns, or queueing tasks.
            existing_rows = Row.objects.filter(dataset=dataset, deleted=False)
            current_row_count = existing_rows.count()
            new_row_count = validated_data["num_rows"]
            new_rows_id = []
            rows_to_add_count = max(new_row_count - current_row_count, 0)

            # Only charge row-add usage when this edit actually appends rows.
            # Description-only config saves should not mutate existing status
            # or consume row capacity.
            if (
                rows_to_add_count > 0
                and log_and_deduct_cost_for_resource_request is not None
            ):
                call_log_row = log_and_deduct_cost_for_resource_request(
                    _request_organization(request),
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": rows_to_add_count},
                    workspace=request.workspace,
                )
                row_refusal = dataset_row_add_refusal(
                    call_log_row, ROW_LIMIT_REACHED_MESSAGE
                )
                if row_refusal is not None:
                    return row_refusal
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            # Update the dataset name if it changed
            if new_dataset_name != dataset.name:
                dataset.name = new_dataset_name
                dataset.save()

            # Handle column changes
            existing_columns = Column.objects.filter(dataset=dataset, deleted=False)
            existing_column_names = {col.name for col in existing_columns}
            new_columns_spec = validated_data["columns"]
            new_column_names = {col["name"] for col in new_columns_spec}

            columns_to_add_spec = [
                col
                for col in new_columns_spec
                if col["name"] not in existing_column_names
            ]
            columns_to_remove = [
                col for col in existing_columns if col.name not in new_column_names
            ]

            if columns_to_remove:
                now = timezone.now()
                for column in columns_to_remove:
                    column.deleted = True
                    column.deleted_at = now
                    column.save(update_fields=["deleted", "deleted_at"])
                    Cell.objects.filter(
                        column=column, dataset=dataset, deleted=False
                    ).update(deleted=True, deleted_at=now)

            newly_created_columns = []
            new_column_ids = []
            if columns_to_add_spec:
                existing_rows_for_new_cols = Row.objects.filter(
                    dataset=dataset, deleted=False
                )
                cells_to_create = []
                for col_spec in columns_to_add_spec:
                    new_column = Column.objects.create(
                        id=uuid.uuid4(),
                        name=col_spec["name"],
                        data_type=determine_data_type_syn_data(col_spec["data_type"]),
                        source=SourceChoices.OTHERS.value,
                        dataset=dataset,
                        status=StatusType.RUNNING.value,
                    )
                    newly_created_columns.append(new_column)
                    new_column_ids.append(str(new_column.id))
                    for row in existing_rows_for_new_cols:
                        cells_to_create.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=dataset,
                                column=new_column,
                                row=row,
                                value=None,
                                status=CellStatus.RUNNING.value,
                            )
                        )
                Cell.objects.bulk_create(cells_to_create)

                # Generate data for new columns in existing rows
                gen_new_cols_data = [
                    c for c in columns_to_add_spec if not c.get("skip", False)
                ]
                if gen_new_cols_data and existing_rows_for_new_cols.exists():
                    row_ids = list(
                        existing_rows_for_new_cols.values_list("id", flat=True)
                    )
                    payload_validated_data = {
                        "dataset": {
                            "description": validated_data["dataset"].get(
                                "description", ""
                            ),
                            "objective": validated_data["dataset"].get("objective", ""),
                            "patterns": validated_data["dataset"].get("patterns", ""),
                        }
                    }
                    generate_new_columns.delay(
                        dataset_id=str(dataset.id),
                        row_ids=row_ids,
                        validated_data=payload_validated_data,
                        new_columns_required_info=gen_new_cols_data,
                        new_column_db_model_ids=[c.id for c in newly_created_columns],
                        gen_columns=[],
                        max_order=len(row_ids),
                    )

            if new_row_count > current_row_count:
                last_row = (
                    Row.all_objects.filter(dataset=dataset).order_by("-order").first()
                )
                max_order = last_row.order if last_row else -1

                new_rows = [
                    Row(id=uuid.uuid4(), dataset=dataset, order=max_order + 1 + i)
                    for i in range(rows_to_add_count)
                ]
                new_rows_id = [str(r.id) for r in new_rows]
                Row.objects.bulk_create(new_rows)

                all_columns = Column.objects.filter(dataset=dataset, deleted=False)
                cells_to_create = []
                for row_id in new_rows_id:
                    for col in all_columns:
                        cells_to_create.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=dataset,
                                column=col,
                                row_id=row_id,
                                value=None,
                                status=CellStatus.RUNNING.value,
                            )
                        )
                Cell.objects.bulk_create(cells_to_create)

                # Generate data for new rows
                gen_cols_data = [
                    c for c in new_columns_spec if not c.get("skip", False)
                ]
                payload_validated_data = {
                    "dataset": {
                        "description": validated_data["dataset"].get("description", ""),
                        "objective": validated_data["dataset"].get("objective", ""),
                        "patterns": validated_data["dataset"].get("patterns", ""),
                    },
                    "num_rows": len(new_rows_id),
                }
                generate_new_rows.delay(
                    dataset_id=str(dataset.id),
                    validated_data=payload_validated_data,
                    gen_columns=gen_cols_data,
                    new_rows_id=new_rows_id,
                )

            elif new_row_count < current_row_count:
                rows_to_remove_count = current_row_count - new_row_count
                rows_to_remove = existing_rows.order_by("-order")[:rows_to_remove_count]
                row_ids_to_remove = [r.id for r in rows_to_remove]
                now = timezone.now()
                Row.objects.filter(id__in=row_ids_to_remove, deleted=False).update(
                    deleted=True, deleted_at=now
                )
                Cell.objects.filter(
                    row_id__in=row_ids_to_remove, dataset=dataset, deleted=False
                ).update(deleted=True, deleted_at=now)

            # Update column order and config
            current_column_order = dataset.column_order or []
            current_column_config = dataset.column_config or {}

            updated_column_order = [
                col_id
                for col_id in current_column_order
                if Column.objects.filter(id=col_id, deleted=False).exists()
            ]
            for col_id in new_column_ids:
                if col_id not in updated_column_order:
                    updated_column_order.append(col_id)
                if col_id not in current_column_config:
                    current_column_config[col_id] = {
                        "is_visible": True,
                        "is_frozen": None,
                    }

            dataset.column_order = updated_column_order
            dataset.column_config = {
                col_id: config
                for col_id, config in current_column_config.items()
                if Column.objects.filter(id=col_id, deleted=False).exists()
            }

            config_data = validated_data.copy()
            if config_data.get("kb_id"):
                config_data["kb_id"] = str(config_data["kb_id"])
            dataset.synthetic_dataset_config = config_data
            dataset.save()

            return self._gm.success_response(
                {
                    "message": "Synthetic dataset configuration updated successfully. Data generation started.",
                    "data": {
                        "dataset_id": str(dataset.id),
                        "dataset_name": dataset.name,
                        "num_rows": validated_data["num_rows"],
                        "num_columns": len(validated_data["columns"]),
                    },
                }
            )

        except Exception as e:
            logger.exception(f"Error in updating synthetic dataset config: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_SYNTHETIC_DATASET_CONFIG")
            )

    @transaction.atomic
    def _append_rows(self, request, dataset_id, validated_data):
        """Append an editor batch without reconciling or regenerating saved data."""
        dataset = (
            _request_dataset_queryset(request)
            .select_for_update(of=("self",))
            .filter(id=dataset_id)
            .first()
        )
        if not dataset:
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        if not dataset.synthetic_dataset_config:
            return self._gm.bad_request(get_error_message("NOT_A_SYNTHETIC_DATASET"))

        new_name = validated_data["dataset"]["name"]
        if (
            new_name != dataset.name
            and _request_dataset_queryset(request)
            .filter(name=new_name)
            .exclude(id=dataset.id)
            .exists()
        ):
            return self._gm.bad_request(get_error_message("DATASET_EXIST_IN_ORG"))

        count = validated_data["num_rows"]
        if log_and_deduct_cost_for_resource_request is not None:
            call_log_row = log_and_deduct_cost_for_resource_request(
                _request_organization(request),
                api_call_type=APICallTypeChoices.ROW_ADD.value,
                config={"total_rows": count},
                workspace=request.workspace,
            )
            row_refusal = dataset_row_add_refusal(
                call_log_row, ROW_LIMIT_REACHED_MESSAGE
            )
            if row_refusal is not None:
                return row_refusal
            call_log_row.status = APICallStatusChoices.SUCCESS.value
            call_log_row.save()

        columns = list(Column.objects.filter(dataset=dataset, deleted=False))
        existing_names = {column.name for column in columns}
        gen_columns = [c for c in validated_data["columns"] if not c.get("skip", False)]
        generated_names = {column["name"] for column in gen_columns}
        column_order = list(dataset.column_order or [])
        column_config = dict(dataset.column_config or {})
        new_columns = []
        for spec in validated_data["columns"]:
            if spec["name"] in existing_names:
                continue
            column = Column.objects.create(
                id=uuid.uuid4(),
                dataset=dataset,
                name=spec["name"],
                data_type=determine_data_type_syn_data(spec["data_type"]),
                source=SourceChoices.OTHERS.value,
                status=(
                    StatusType.RUNNING.value
                    if spec["name"] in generated_names
                    else StatusType.COMPLETED.value
                ),
            )
            columns.append(column)
            new_columns.append(column)
            column_order.append(str(column.id))
            column_config[str(column.id)] = {"is_visible": True, "is_frozen": None}

        # New schema fields get empty cells on old rows, never generation jobs.
        if new_columns:
            existing_rows = list(Row.objects.filter(dataset=dataset, deleted=False))
            Cell.objects.bulk_create(
                [
                    Cell(
                        id=uuid.uuid4(),
                        dataset=dataset,
                        row=row,
                        column=column,
                        value=None,
                        status=CellStatus.PASS.value,
                    )
                    for row in existing_rows
                    for column in new_columns
                ]
            )

        last_row = Row.objects.filter(dataset=dataset).order_by("-order").first()
        start_order = last_row.order + 1 if last_row else 0
        new_rows = [
            Row(id=uuid.uuid4(), dataset=dataset, order=start_order + i)
            for i in range(count)
        ]
        Row.objects.bulk_create(new_rows)
        Cell.objects.bulk_create(
            [
                Cell(
                    id=uuid.uuid4(),
                    dataset=dataset,
                    row=row,
                    column=column,
                    value=None,
                    status=(
                        CellStatus.RUNNING.value
                        if column.name in generated_names
                        else CellStatus.PASS.value
                    ),
                )
                for row in new_rows
                for column in columns
            ]
        )

        # Operation flags belong to this request, not the saved generation schema.
        config = {
            key: value
            for key, value in validated_data.items()
            if key not in {"generation_mode", "regenerate"}
        }
        if config.get("kb_id"):
            config["kb_id"] = str(config["kb_id"])
        dataset.name = new_name
        dataset.column_order = column_order
        dataset.column_config = column_config
        dataset.synthetic_dataset_config = config
        dataset.save()

        new_rows_id = [str(row.id) for row in new_rows]
        transaction.on_commit(
            lambda: generate_new_rows.delay(
                dataset_id=str(dataset.id),
                validated_data={
                    "dataset": dict(validated_data["dataset"]),
                    "num_rows": count,
                },
                gen_columns=gen_columns,
                new_rows_id=new_rows_id,
            )
        )
        return self._gm.success_response(
            {
                "message": "Synthetic dataset configuration updated successfully. Data generation started.",
                "data": {
                    "dataset_id": str(dataset.id),
                    "dataset_name": dataset.name,
                    "num_rows": count,
                    "num_columns": len(columns),
                },
            }
        )

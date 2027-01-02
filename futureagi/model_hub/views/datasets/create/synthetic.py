import traceback
import uuid

import structlog
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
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
    knowledge_base_has_indexed_content,
    resolve_request_knowledge_base,
)
from model_hub.tasks.develop_dataset import (
    clear_synthetic_generation_error,
    create_synthetic_dataset,
    generate_new_columns,
    generate_new_rows,
)
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from model_hub.utils.workspace_scope import request_organization
from model_hub.views.utils.dataset_limit import (
    dataset_add_refusal,
    dataset_row_limit_reached_response,
)
from model_hub.views.utils.synthetic_data import determine_data_type_syn_data
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import DatasetLimitCheckFailedErrorSerializer
from tfc.utils.base_viewset import no_workspace_q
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

SYNTHETIC_CONFIG_VERSION = 1
SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL = "total"
SYNTHETIC_NUM_ROWS_SEMANTICS_BATCH = "batch"

_EXPERIMENT_SOURCES = (
    SourceChoices.EXPERIMENT.value,
    SourceChoices.EXPERIMENT_EVALUATION.value,
    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
)


def _coerce_non_negative_int(value):
    """Return a non-negative integer for valid numeric values, else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = int(stripped)
        except ValueError:
            return None
        return parsed if parsed >= 0 else None
    return None


def normalize_synthetic_dataset_config(raw_config, *, live_row_count=None):
    """Return a backward- and forward-compatible view of ``synthetic_dataset_config``.

    Tolerates:
    - Legacy pre-versioned rows (no ``config_version`` / ``num_rows_semantics``
      marker) where ``num_rows`` is an int, a numeric string, or missing/null.
    - Batch-marked rows (``num_rows_semantics == "batch"`` or
      ``config_version >= 2``) where ``num_rows`` may hold an append batch size
      rather than total dataset rows; resolves ``num_rows`` to
      ``total_num_rows`` or ``live_row_count`` so readers expecting total rows
      never truncate existing rows on a round-trip save.
    """
    if not isinstance(raw_config, dict) or not raw_config:
        return {}

    config = dict(raw_config)
    version = _coerce_non_negative_int(config.get("config_version"))
    if version is None or version < 1:
        version = SYNTHETIC_CONFIG_VERSION

    raw_semantics = config.get("num_rows_semantics")
    raw_num_rows = _coerce_non_negative_int(config.get("num_rows"))

    is_batch_semantics = raw_semantics == SYNTHETIC_NUM_ROWS_SEMANTICS_BATCH or (
        version >= 2 and raw_semantics != SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL
    )

    if is_batch_semantics:
        total_rows = _coerce_non_negative_int(config.get("total_num_rows"))
        active_rows = (
            max(int(live_row_count), 0) if live_row_count is not None else None
        )
        if total_rows is None:
            if active_rows is not None:
                total_rows = active_rows
            else:
                total_rows = raw_num_rows if raw_num_rows is not None else 0
        elif active_rows is not None and total_rows < active_rows:
            total_rows = active_rows
        if "batch_num_rows" not in config and raw_num_rows is not None:
            config["batch_num_rows"] = raw_num_rows
        if "total_num_rows" in config:
            config["total_num_rows"] = total_rows
        config["num_rows"] = total_rows
        config["num_rows_semantics"] = SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL
    else:
        resolved_rows = raw_num_rows
        if resolved_rows is None and live_row_count is not None:
            resolved_rows = max(int(live_row_count), 0)
        if resolved_rows is None:
            resolved_rows = 0
        config["num_rows"] = resolved_rows
        config["num_rows_semantics"] = SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL

    config["config_version"] = version
    return config


def read_synthetic_dataset_config(dataset):
    """Read and normalize ``dataset.synthetic_dataset_config`` without mutating DB state."""
    raw_config = getattr(dataset, "synthetic_dataset_config", None)
    if not isinstance(raw_config, dict) or not raw_config:
        return {}

    version = _coerce_non_negative_int(raw_config.get("config_version"))
    raw_semantics = raw_config.get("num_rows_semantics")
    raw_num_rows = _coerce_non_negative_int(raw_config.get("num_rows"))
    is_batch_semantics = raw_semantics == SYNTHETIC_NUM_ROWS_SEMANTICS_BATCH or (
        version is not None
        and version >= 2
        and raw_semantics != SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL
    )
    needs_live_count = raw_num_rows is None or is_batch_semantics
    live_row_count = (
        Row.objects.filter(dataset=dataset, deleted=False).count()
        if needs_live_count and getattr(dataset, "pk", None) is not None
        else None
    )
    return normalize_synthetic_dataset_config(
        raw_config,
        live_row_count=live_row_count,
    )


def stamp_synthetic_dataset_config(
    config_data,
    *,
    semantics=SYNTHETIC_NUM_ROWS_SEMANTICS_TOTAL,
):
    """Stamp ``config_version`` and ``num_rows_semantics`` on persisted config dicts."""
    stamped = dict(config_data)
    if stamped.get("kb_id"):
        stamped["kb_id"] = str(stamped["kb_id"])
    stamped["config_version"] = SYNTHETIC_CONFIG_VERSION
    stamped["num_rows_semantics"] = semantics
    return stamped


def _synthetic_config_column_names(raw_config) -> set[str]:
    """Return column names previously managed by ``synthetic_dataset_config``."""
    if not isinstance(raw_config, dict):
        return set()
    columns = raw_config.get("columns")
    if not isinstance(columns, list):
        return set()
    return {
        col["name"]
        for col in columns
        if isinstance(col, dict) and isinstance(col.get("name"), str)
    }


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


def _knowledge_base_refusal(gm, request, validated_data):
    """Return a 400 response if the selected knowledge base cannot be used.

    Runs before any usage charge, task or dataset change.
    """
    kb_id = validated_data.get("kb_id")
    if not kb_id:
        return None
    try:
        kb = resolve_request_knowledge_base(kb_id, request)
    except KnowledgeBaseUnavailable:
        return gm.bad_request(get_error_message("KNOWLEDGE_BASE_NOT_FOUND"))
    if not knowledge_base_has_indexed_content(kb):
        return gm.bad_request(
            "Knowledge base has no indexed files available for synthetic data generation."
        )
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

                org = _request_organization(request)
                if org is None:
                    return self._gm.forbidden_response(
                        "Organization context is required."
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
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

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

            # if len(set(validated_data['columns']) != len(validated_data['columns'])):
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
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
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
                dataset = None
                try:
                    with transaction.atomic():
                        dataset = dataset_serializer.save(
                            workspace=getattr(request, "workspace", None)
                        )

                        # Store the validated_data with explicit schema version markers
                        dataset.synthetic_dataset_config = (
                            stamp_synthetic_dataset_config(validated_data)
                        )
                        dataset.failure_reason = None
                        dataset.status = StatusType.RUNNING.value
                        dataset.save()

                        column_order = []
                        column_config = {}
                        columns_to_create = []

                        for column_data in validated_data["columns"]:
                            data_type = determine_data_type_syn_data(
                                column_data["data_type"]
                            )
                            column_id = uuid.uuid4()
                            columns_to_create.append(
                                Column(
                                    id=column_id,
                                    name=column_data["name"],
                                    data_type=data_type,
                                    source=SourceChoices.OTHERS.value,
                                    dataset=dataset,
                                    status=StatusType.RUNNING.value,
                                )
                            )
                            column_order.append(str(column_id))
                            column_config[str(column_id)] = {
                                "is_visible": True,
                                "is_frozen": None,
                            }

                        Column.objects.bulk_create(columns_to_create)
                        dataset.column_order = column_order
                        dataset.column_config = column_config
                        dataset.save(
                            update_fields=[
                                "column_order",
                                "column_config",
                                "updated_at",
                            ]
                        )

                        rows_to_create = [
                            Row(id=uuid.uuid4(), dataset=dataset, order=i)
                            for i in range(validated_data["num_rows"])
                        ]
                        Row.objects.bulk_create(rows_to_create, batch_size=1000)

                        cells_to_create = [
                            Cell(
                                id=uuid.uuid4(),
                                dataset=dataset,
                                column_id=col_id,
                                row=row,
                                value=None,
                                status=CellStatus.RUNNING.value,
                            )
                            for row in rows_to_create
                            for col_id in column_order
                        ]
                        Cell.objects.bulk_create(cells_to_create, batch_size=1000)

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
                    if dataset is not None and getattr(dataset, "pk", None):
                        from model_hub.tasks.develop_dataset import (
                            mark_synthetic_dataset_failed,
                        )

                        mark_synthetic_dataset_failed(
                            dataset.id,
                            get_error_message("FAILED_TO_CREATE_SYNTHETIC_DATASET"),
                        )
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
        responses={
            200: SyntheticDatasetConfigResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, dataset_id, *args, **kwargs):
        try:
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # Check if this is a synthetic dataset (has synthetic_dataset_config)
            if not dataset.synthetic_dataset_config:
                return self._gm.bad_request(
                    get_error_message("NOT_A_SYNTHETIC_DATASET")
                )

            return self._gm.success_response(
                {
                    "message": "Synthetic dataset configuration retrieved successfully",
                    "data": read_synthetic_dataset_config(dataset),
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

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            cred_refusal = _synthetic_credentials_refusal(
                self._gm, request, organization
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

                    dataset.synthetic_dataset_config = stamp_synthetic_dataset_config(
                        validated_data
                    )
                    if isinstance(dataset.dataset_config, dict):
                        dataset.dataset_config.pop("synthetic_generation_error", None)
                        dataset.dataset_config.pop("synthetic_generation_status", None)
                    dataset.save()

                    # One unit: a job that cannot be started leaves the dataset as
                    # it was. A job that starts before the commit waits for it, as
                    # it locks the dataset first.
                    request_uuid = task_manager.start_task(str(dataset.id))
                    try:
                        # Clear again after registering request_uuid so a replaced
                        # run that failed before start_task cannot leave a stale
                        # error behind.
                        clear_synthetic_generation_error(dataset.id, request_uuid)
                        # The dataset stays locked until the job is accepted, so
                        # the wait for a slow job queue has an end.
                        create_synthetic_dataset.apply_async(
                            kwargs={
                                "validated_data": validated_data,
                                "dataset_id": dataset.id,
                                "organization_id": organization.id,
                                "creating_synthetic_dataset": True,
                                "request_uuid": request_uuid,
                            },
                            dispatch_timeout_seconds=10,
                        )
                    except Exception:
                        # The page must not wait for a run that never started, and
                        # one that did start after all must not replace the rows.
                        task_manager.stop_task(str(dataset.id), request_uuid)
                        task_manager.clear_task_data(str(dataset.id))
                        task_manager.operation_regenerate_key(str(dataset.id), "remove")
                        raise
                return self._gm.success_response(
                    {
                        "message": "Synthetic dataset configuration updated successfully. Data generation started.",
                        "data": {
                            "dataset_id": str(dataset.id),
                            "dataset_name": dataset.name,
                        },
                    }
                )

            new_dataset_name = validated_data["dataset"]["name"]
            if (
                new_dataset_name != dataset.name
                and _request_dataset_queryset(request)
                .filter(name=new_dataset_name)
                .exclude(id=dataset.id)
                .exists()
            ):
                return self._gm.bad_request(get_error_message("DATASET_EXIST_IN_ORG"))

            existing_rows = Row.objects.filter(dataset=dataset, deleted=False)
            current_row_count = existing_rows.count()
            new_row_count = validated_data["num_rows"]
            rows_to_add_count = max(new_row_count - current_row_count, 0)

            # Only charge row-add usage when this edit actually appends rows.
            # Description-only config saves should not mutate existing status
            # or consume row capacity. The check runs before any mutation so a
            # refusal leaves the dataset untouched.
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
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            # Remove regenerate flag when regenerate is false or not present
            task_manager.operation_regenerate_key(str(dataset_id), "remove")

            # Update the dataset name if it changed
            if new_dataset_name != dataset.name:
                dataset.name = new_dataset_name
                dataset.save()

            # Handle column changes. Only remove columns previously managed by
            # synthetic_dataset_config so hand-added user columns and
            # non-synthetic columns (evaluations, dynamic ops, experiments)
            # are preserved with their cells intact.
            existing_columns = Column.objects.filter(dataset=dataset, deleted=False)
            existing_column_names = {col.name for col in existing_columns}
            previous_synthetic_column_names = _synthetic_config_column_names(
                dataset.synthetic_dataset_config
            )
            new_columns_spec = validated_data["columns"]
            new_column_names = {col["name"] for col in new_columns_spec}

            columns_to_add_spec = [
                col
                for col in new_columns_spec
                if col["name"] not in existing_column_names
            ]
            columns_to_remove = [
                col
                for col in existing_columns
                if col.name not in new_column_names
                and col.name in previous_synthetic_column_names
                and col.source == SourceChoices.OTHERS.value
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
            generated_new_column_ids = []
            new_column_ids = []
            if columns_to_add_spec:
                existing_rows_for_new_cols = list(
                    Row.objects.filter(dataset=dataset, deleted=False)
                )
                has_existing_rows = bool(existing_rows_for_new_cols)
                cells_to_create = []
                for col_spec in columns_to_add_spec:
                    will_generate_existing = (
                        not col_spec.get("skip", False) and has_existing_rows
                    )
                    new_column = Column.objects.create(
                        id=uuid.uuid4(),
                        name=col_spec["name"],
                        data_type=determine_data_type_syn_data(col_spec["data_type"]),
                        source=SourceChoices.OTHERS.value,
                        dataset=dataset,
                        status=(
                            StatusType.RUNNING.value
                            if will_generate_existing
                            else StatusType.COMPLETED.value
                        ),
                    )
                    newly_created_columns.append(new_column)
                    new_column_ids.append(str(new_column.id))
                    if will_generate_existing:
                        generated_new_column_ids.append(new_column.id)
                    for row in existing_rows_for_new_cols:
                        cells_to_create.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=dataset,
                                column=new_column,
                                row=row,
                                value=None if will_generate_existing else "",
                                status=(
                                    CellStatus.RUNNING.value
                                    if will_generate_existing
                                    else CellStatus.PASS.value
                                ),
                            )
                        )
                if cells_to_create:
                    Cell.objects.bulk_create(cells_to_create)

                # Generate data for new columns in existing rows
                gen_new_cols_data = [
                    c for c in columns_to_add_spec if not c.get("skip", False)
                ]
                if gen_new_cols_data and has_existing_rows:
                    row_ids = [row.id for row in existing_rows_for_new_cols]
                    payload_validated_data = {
                        "dataset": {
                            "description": validated_data["dataset"].get(
                                "description", ""
                            ),
                            "objective": validated_data["dataset"].get("objective", ""),
                            "patterns": validated_data["dataset"].get("patterns", ""),
                        }
                    }
                    try:
                        generate_new_columns.delay(
                            dataset_id=str(dataset.id),
                            row_ids=row_ids,
                            validated_data=payload_validated_data,
                            new_columns_required_info=gen_new_cols_data,
                            new_column_db_model_ids=generated_new_column_ids,
                            gen_columns=[],
                            max_order=len(row_ids),
                        )
                    except Exception:
                        Cell.no_workspace_objects.filter(
                            dataset=dataset,
                            column_id__in=generated_new_column_ids,
                            row_id__in=row_ids,
                            status=CellStatus.RUNNING.value,
                            deleted=False,
                        ).update(
                            status=CellStatus.ERROR.value,
                            value_infos={
                                "reason": "Synthetic column generation could not be queued."
                            },
                        )
                        Column.no_workspace_objects.filter(
                            id__in=generated_new_column_ids,
                            status=StatusType.RUNNING.value,
                            deleted=False,
                        ).update(status=StatusType.FAILED.value)
                        raise

            # Handle row changes
            new_rows_id = []

            if new_row_count > current_row_count:
                last_row = existing_rows.order_by("-order").first()
                max_order = last_row.order if last_row else -1

                new_rows = [
                    Row(id=uuid.uuid4(), dataset=dataset, order=max_order + 1 + i)
                    for i in range(rows_to_add_count)
                ]
                new_rows_id = [str(r.id) for r in new_rows]
                Row.objects.bulk_create(new_rows)

                gen_cols_data = [
                    c for c in new_columns_spec if not c.get("skip", False)
                ]
                generated_column_names = {c["name"] for c in gen_cols_data}
                all_columns = list(
                    Column.objects.filter(dataset=dataset, deleted=False).exclude(
                        source__in=_EXPERIMENT_SOURCES
                    )
                )
                cells_to_create = []
                for row_id in new_rows_id:
                    for col in all_columns:
                        is_generated = (
                            col.name in generated_column_names
                            and col.source == SourceChoices.OTHERS.value
                        )
                        cells_to_create.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=dataset,
                                column=col,
                                row_id=row_id,
                                value=None if is_generated else "",
                                status=CellStatus.RUNNING.value
                                if is_generated
                                else CellStatus.PASS.value,
                            )
                        )
                Cell.objects.bulk_create(cells_to_create)

                # Generate data for new rows
                payload_validated_data = {
                    "dataset": {
                        "description": validated_data["dataset"].get("description", ""),
                        "objective": validated_data["dataset"].get("objective", ""),
                        "patterns": validated_data["dataset"].get("patterns", ""),
                    },
                    "num_rows": len(new_rows_id),
                }
                try:
                    generate_new_rows.delay(
                        dataset_id=str(dataset.id),
                        validated_data=payload_validated_data,
                        gen_columns=gen_cols_data,
                        new_rows_id=new_rows_id,
                    )
                except Exception:
                    Cell.no_workspace_objects.filter(
                        dataset=dataset,
                        row_id__in=new_rows_id,
                        status=CellStatus.RUNNING.value,
                        deleted=False,
                    ).update(
                        status=CellStatus.ERROR.value,
                        value_infos={
                            "reason": "Synthetic row generation could not be queued."
                        },
                    )
                    Column.no_workspace_objects.filter(
                        dataset=dataset,
                        name__in=generated_column_names,
                        status=StatusType.RUNNING.value,
                        deleted=False,
                    ).exclude(id__in=generated_new_column_ids).update(
                        status=StatusType.COMPLETED.value
                    )
                    raise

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

            dataset.synthetic_dataset_config = stamp_synthetic_dataset_config(
                validated_data
            )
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

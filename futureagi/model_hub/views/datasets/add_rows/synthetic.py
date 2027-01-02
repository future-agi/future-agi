import traceback

import structlog
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
)
from model_hub.serializers.develop_dataset import SyntheticDataSerializer
from model_hub.serializers.develop_dataset_contracts import (
    DevelopDatasetMessageResponseSerializer,
)
from model_hub.services.dataset_share import SharingRefusal, require_saved_edit
from model_hub.services.dataset_updated_time import mark_dataset_updated
from model_hub.services.knowledge_base_scope import (
    KnowledgeBaseUnavailable,
    knowledge_base_has_indexed_content,
    resolve_request_knowledge_base,
)
from model_hub.tasks.develop_dataset import generate_new_columns, generate_new_rows
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from model_hub.utils.workspace_scope import request_organization
from model_hub.views.utils.dataset_limit import dataset_row_limit_reached_response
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
    # An install without ee/.
    ROW_LIMIT_REACHED_MESSAGE = None  # type: ignore[assignment]
    log_and_deduct_cost_for_resource_request = None  # type: ignore[assignment]

logger = structlog.get_logger(__name__)

_EXPERIMENT_SOURCES = (
    SourceChoices.EXPERIMENT.value,
    SourceChoices.EXPERIMENT_EVALUATION.value,
    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
)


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


def _synthetic_credentials_refusal(gm, request, organization):
    """Return a structured 400 response when no synthetic LLM provider is configured.

    Runs before column/row mutation or task enqueue so callers receive an
    immediate actionable 4xx instead of failing asynchronously with
    SyntheticDataCredentialsError.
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


def _synthetic_feature_refusal(gm, organization):
    """The refusal creating a synthetic dataset gives, or None to proceed."""
    try:
        from ee.usage.services.entitlements import Entitlements
    except ImportError:
        Entitlements = None  # type: ignore[assignment,misc]  # an install without ee/
    if Entitlements is not None:
        check = Entitlements.check_feature(str(organization.id), "has_synthetic_data")
        if not check.allowed:
            return gm.forbidden_response(check.reason)
    try:
        from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (  # noqa: F401
            SyntheticDataAgent,
        )
    except ImportError:
        return gm.forbidden_response(
            "Synthetic data generation is not available on your plan."
        )
    return None


def _synthetic_usage_refusal(gm, organization):
    """The used-up refusal for generation, asked before any row exists."""
    try:
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.services.metering import check_usage
    except ImportError:
        return None
    check = check_usage(
        str(organization.id), BillingEventType.SYNTHETIC_DATA_GENERATION
    )
    return None if check.allowed else gm.usage_limit_response(check)


def _full_generation_refusal(gm, dataset):
    """Refuse an append the grid would not show.

    The table read hides every row while the whole dataset is being generated
    and after that failed, judged by the same task state.
    """
    if not dataset.synthetic_dataset_config:
        return None
    task = SyntheticTaskManager().get_task_info(str(dataset.id))
    task = task if isinstance(task, dict) else {}
    config = dataset.dataset_config if isinstance(dataset.dataset_config, dict) else {}
    if (
        dataset.status == StatusType.FAILED.value
        or task.get("status") == "failed"
        or config.get("synthetic_generation_status") == "failed"
    ):
        return gm.bad_request(
            "The last generation of this dataset failed. Replace the dataset "
            "first, then add rows to it."
        )
    if task and task.get("progress", 0.0) != 100.0:
        return gm.bad_request(
            "This dataset is still being generated. Add rows when it is finished."
        )
    return None


def _remove_unstarted_rows(
    dataset,
    new_rows_id,
    generated_names,
    *,
    unstarted_new_column_ids=None,
    existing_row_ids=None,
    keep_running_column_ids=None,
):
    """Take back rows (and unstarted new-column cells) of a failed dispatch."""
    now = timezone.now()
    with transaction.atomic():
        Cell.objects.filter(dataset=dataset, row_id__in=new_rows_id).update(
            deleted=True, deleted_at=now
        )
        Row.objects.filter(dataset=dataset, id__in=new_rows_id).update(
            deleted=True, deleted_at=now
        )
        if unstarted_new_column_ids:
            existing_cells = Cell.objects.filter(
                dataset=dataset,
                column_id__in=list(unstarted_new_column_ids),
                status=CellStatus.RUNNING.value,
                deleted=False,
            )
            if existing_row_ids:
                existing_cells = existing_cells.filter(
                    row_id__in=list(existing_row_ids)
                )
            existing_cells.update(
                value="",
                status=CellStatus.PASS.value,
                updated_at=now,
            )
        cols_to_complete = Column.objects.filter(
            dataset=dataset,
            name__in=generated_names,
            status=StatusType.RUNNING.value,
            deleted=False,
        )
        if keep_running_column_ids:
            cols_to_complete = cols_to_complete.exclude(
                id__in=list(keep_running_column_ids)
            )
        cols_to_complete.update(status=StatusType.COMPLETED.value)


class AddSyntheticData(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    # parser_classes = (MultiPartParser, FormParser, JSONParser)
    @validated_request(
        request_serializer=SyntheticDataSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            validated_data = request.validated_data
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
            require_saved_edit(request, dataset)

            if validated_data["num_rows"] < 10:
                return self._gm.bad_request(get_error_message("10_ROWS_REQUIRED"))

            organization = _request_organization(request)
            feature_refusal = _synthetic_feature_refusal(self._gm, organization)
            if feature_refusal is not None:
                return feature_refusal

            generation_refusal = _full_generation_refusal(self._gm, dataset)
            if generation_refusal is not None:
                return generation_refusal

            # Check the selected knowledge base before any column, row or task.
            if validated_data.get("kb_id"):
                try:
                    kb = resolve_request_knowledge_base(
                        validated_data["kb_id"], request
                    )
                except KnowledgeBaseUnavailable:
                    return self._gm.bad_request(
                        get_error_message("KNOWLEDGE_BASE_NOT_FOUND")
                    )
                if not knowledge_base_has_indexed_content(kb):
                    return self._gm.bad_request(
                        "Knowledge base has no indexed files available for "
                        "synthetic data generation."
                    )

            cred_refusal = _synthetic_credentials_refusal(
                self._gm, request, organization
            )
            if cred_refusal is not None:
                return cred_refusal

            columns = validated_data["columns"]
            if len({col["name"] for col in columns}) != len(columns):
                return self._gm.bad_request(get_error_message("DUPLICATE_COLUMN_NAME"))
            gen_columns = [col for col in columns if not col.get("skip", False)]
            new_columns = [col for col in columns if col.get("is_new", False)]
            gen_new_columns = [col for col in gen_columns if col.get("is_new", False)]

            present = list(Column.objects.filter(dataset=dataset, deleted=False))
            data_types = {
                column.name: column.data_type
                for column in present
                if column.source not in _EXPERIMENT_SOURCES
            }
            taken = {column.name for column in present}
            if any(col["name"] in taken for col in new_columns):
                return self._gm.bad_request(
                    get_error_message("COLUMN_EXIST_IN_DATASET")
                )
            # Values for a column the dataset does not have would be generated
            # and then lost.
            missing = [
                col["name"]
                for col in columns
                if not col.get("is_new", False) and col["name"] not in data_types
            ]
            if missing:
                return self._gm.bad_request(
                    "Rows can only be added in the dataset's own columns. Not in "
                    f"this dataset: {', '.join(missing)}."
                )
            for col in columns:
                col["data_type"] = data_types.get(col["name"], col["data_type"])

            usage_refusal = _synthetic_usage_refusal(self._gm, organization)
            if usage_refusal is not None:
                return usage_refusal
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    # The limit is per dataset, so the rows it has count too.
                    config={
                        "total_rows": Row.objects.filter(
                            dataset=dataset, deleted=False
                        ).count()
                        + validated_data["num_rows"]
                    },
                    workspace=getattr(request, "workspace", None),
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            generated_names = {col["name"] for col in gen_columns}
            with transaction.atomic():
                # Appends to one dataset take turns, so row order never collides.
                dataset = Dataset.no_workspace_objects.select_for_update(
                    of=("self",)
                ).get(pk=dataset.pk)
                generated_columns = [
                    Column.objects.create(
                        name=column["name"],
                        data_type=column["data_type"],
                        source=SourceChoices.OTHERS.value,
                        dataset=dataset,
                    )
                    for column in new_columns
                ]
                if generated_columns:
                    dataset.column_order = [
                        *(dataset.column_order or []),
                        *(str(column.id) for column in generated_columns),
                    ]
                    dataset.save()

                rows = Row.objects.filter(dataset=dataset, deleted=False)
                row_ids = list(rows.values_list("id", flat=True))
                last_order = rows.aggregate(last=Max("order"))["last"]
                max_order = -1 if last_order is None else last_order

                if validated_data["fill_existing_rows"]:
                    Cell.objects.bulk_create(
                        [
                            Cell(
                                dataset=dataset,
                                column=column,
                                row_id=row_id,
                                value=None if column.name in generated_names else "",
                                status=CellStatus.RUNNING.value
                                if column.name in generated_names
                                else CellStatus.PASS.value,
                            )
                            for row_id in row_ids
                            for column in generated_columns
                        ],
                        batch_size=1000,
                    )

                new_rows = Row.objects.bulk_create(
                    [
                        Row(dataset=dataset, order=max_order + 1 + index)
                        for index in range(validated_data["num_rows"])
                    ]
                )
                new_rows_id = [str(row.id) for row in new_rows]
                fill_columns = list(
                    Column.objects.filter(dataset=dataset, deleted=False).exclude(
                        source__in=_EXPERIMENT_SOURCES
                    )
                )
                # Only the generated columns wait for the job. Evaluation, prompt
                # and hand-made columns are blank in the new rows.
                Cell.objects.bulk_create(
                    [
                        Cell(
                            dataset=dataset,
                            column=column,
                            row=row,
                            value=None if column.name in generated_names else "",
                            status=CellStatus.RUNNING.value
                            if column.name in generated_names
                            else CellStatus.PASS.value,
                        )
                        for row in new_rows
                        for column in fill_columns
                    ],
                    batch_size=1000,
                )
                Column.objects.filter(
                    pk__in=[c.pk for c in fill_columns if c.name in generated_names]
                ).update(status=StatusType.RUNNING.value)

            generated_new_column_ids = [
                c.id for c in generated_columns if c.name in generated_names
            ]
            new_cols_dispatched = False
            try:
                if (
                    validated_data["fill_existing_rows"]
                    and gen_new_columns
                    and generated_new_column_ids
                ):
                    generate_new_columns.delay(
                        dataset_id=dataset_id,
                        row_ids=row_ids,
                        validated_data=validated_data,
                        new_columns_required_info=gen_new_columns,
                        new_column_db_model_ids=generated_new_column_ids,
                        gen_columns=gen_columns,
                        max_order=max_order,
                    )
                    new_cols_dispatched = True
                generate_new_rows.delay(
                    dataset_id,
                    {**validated_data, "append_only": True},
                    gen_columns,
                    new_rows_id,
                )
            except Exception:
                logger.exception(
                    "synthetic_append_dispatch_failed", dataset_id=str(dataset_id)
                )
                _remove_unstarted_rows(
                    dataset,
                    new_rows_id,
                    generated_names,
                    unstarted_new_column_ids=(
                        None if new_cols_dispatched else generated_new_column_ids
                    ),
                    existing_row_ids=row_ids,
                    keep_running_column_ids=(
                        generated_new_column_ids if new_cols_dispatched else None
                    ),
                )
                return self._gm.internal_server_error_response(
                    get_error_message("FAILED_TO_ADD_SYNTHETIC_DATA")
                )

            mark_dataset_updated(dataset.pk)
            return self._gm.success_response("Data Generation Started")

        except SharingRefusal as refused:
            return Response(refused.detail, status=refused.status_code)

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in adding synthetic dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_SYNTHETIC_DATA")
            )

import traceback
import uuid
from typing import Any

import structlog
from django.db import transaction
from django.db.models import Q
from django.forms import model_to_dict
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.choices import ModelTypes, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentDatasetTable
from model_hub.models.run_prompt import RunPrompter
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    CreateDatasetFromExperimentRequestSerializer,
)
from model_hub.serializers.develop_dataset import DatasetSerializer
from model_hub.serializers.develop_dataset_contracts import (
    DevelopDatasetMessageResponseSerializer,
)
from model_hub.services.column_state_reconciler import (
    sanitize_copied_cell_status,
    sanitize_copied_column_status,
)
from model_hub.utils.optimizer_prompt_text import (
    OptimizerCopyRefused,
    optimizer_column_references,
    prompt_columns_belong_to_dataset,
    remap_optimizer_messages,
)
from model_hub.utils.workspace_scope import request_organization
from model_hub.validators.dataset_validators import validate_dataset_name_unique
from model_hub.views.eval_runner import (
    EvaluationRunner,
    _extract_column_id_and_path,
)
from model_hub.views.utils.dataset_limit import dataset_add_refusal
from model_hub.views.utils.utils import get_recommendations
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.middleware.workspace_context import get_current_workspace
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import DatasetLimitCheckFailedErrorSerializer
from tfc.utils.base_viewset import no_workspace_q
from tfc.utils.drf_hardening import SafeJSONParser as JSONParser
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.parse_errors import parse_serialized_errors

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_resource_request
except ImportError:
    log_and_deduct_cost_for_resource_request = None

logger = structlog.get_logger(__name__)


def _copied_eval_config(
    config: dict[str, Any], column_id_mapping: dict[str, str], output_column_id: str
) -> dict[str, Any]:
    """An evaluation's config, reading the copy's columns.

    ``output`` is the experiment column the evaluation scored. Raises KeyError
    for a reference with no column in the copy, such as ``prompt_chain``.
    """

    def copied(reference: Any) -> Any:
        if not reference:
            return reference
        text = str(reference).strip()
        if text.lower() == "output":
            return column_id_mapping[output_column_id]
        column_id = str(_extract_column_id_and_path(text)[0])
        # A JSON path or index after the id is kept.
        return column_id_mapping[column_id.lower()] + text[len(column_id) :]

    new_config = dict(config)
    mapping = config.get("mapping") or {}
    if mapping:
        new_config["mapping"] = {
            key: [copied(item) for item in value]
            if isinstance(value, list)
            else copied(value)
            for key, value in mapping.items()
        }
    settings = config.get("config") or {}
    if settings.get("input"):
        new_config["config"] = {
            **settings,
            "input": [
                "{{" + copied(str(item).replace("{{", "").replace("}}", "")) + "}}"
                for item in settings["input"]
            ],
        }
    return new_config


def _request_organization(request):
    return request_organization(request)


def _request_workspace_filter(request, field_name="workspace"):
    workspace = getattr(request, "workspace", None) or get_current_workspace()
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


def _request_experiment_dataset_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return ExperimentDatasetTable.objects.none()
    fk_scope = Q(experiment__dataset__organization=organization) & (
        _request_workspace_filter(request, field_name="experiment__dataset__workspace")
    )
    legacy_scope = Q(
        experiments_datasets_created__dataset__organization=organization
    ) & (
        _request_workspace_filter(
            request, field_name="experiments_datasets_created__dataset__workspace"
        )
    )
    return ExperimentDatasetTable.objects.filter(
        fk_scope | legacy_scope,
        deleted=False,
    ).distinct()


def _experiment_for_dataset(experiment_dataset, request):
    organization = _request_organization(request)
    if organization is None:
        return None
    datasets = Dataset.no_workspace_objects.filter(
        _request_workspace_filter(request),
        organization=organization,
        deleted=False,
    )
    if experiment_dataset.experiment_id:
        experiment = experiment_dataset.experiment
        if (
            not experiment.deleted
            and datasets.filter(id=experiment.dataset_id).exists()
        ):
            return experiment
        return None
    return experiment_dataset.experiments_datasets_created.filter(
        dataset__in=datasets, deleted=False
    ).first()


class CreateDatasetFromExpView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    def is_valid_uuid4(self, s):
        try:
            val = uuid.UUID(s, version=4)
            # Ensure the string matches the canonical form
            return str(val) == s.lower()
        except (ValueError, AttributeError, TypeError):
            return False

    @validated_request(
        request_serializer=CreateDatasetFromExperimentRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, exp_dataset_id, *args, **kwargs):
        data = request.validated_data
        new_dataset_name = data.get("name")
        model_type = data.get("model_type", ModelTypes.GENERATIVE_LLM.value)

        _org = _request_organization(request)
        if _org is None:
            return self._gm.forbidden_response("Organization context is required.")

        return self._create_dataset_atomic(
            request,
            exp_dataset_id,
            _org=_org,
            new_dataset_name=new_dataset_name,
            model_type=model_type,
        )

    @transaction.atomic
    def _create_dataset_atomic(
        self, request, exp_dataset_id, *, _org, new_dataset_name, model_type
    ):
        try:
            experiment_dataset = (
                _request_experiment_dataset_queryset(request)
                .filter(id=exp_dataset_id)
                .first()
            )
            if not experiment_dataset:
                return self._gm.not_found(
                    get_error_message("EXPERIMENT_DATASET_NOT_FOUND")
                )

            experiment = _experiment_for_dataset(experiment_dataset, request)
            if not experiment:
                return self._gm.not_found(get_error_message("EXPERIMENT_NOT_FOUND"))

            source_dataset_ids = {experiment.dataset_id}
            if experiment.snapshot_dataset_id:
                source_dataset_ids.add(experiment.snapshot_dataset_id)
            # A legacy NULL-workspace source can have a default-workspace snapshot.
            # Admit each independently, then bind reads to each exact ownership.
            source_datasets = list(
                Dataset.no_workspace_objects.filter(
                    _request_workspace_filter(request),
                    id__in=source_dataset_ids,
                    organization=_org,
                    deleted=False,
                )
            )
            if {dataset.id for dataset in source_datasets} != source_dataset_ids:
                raise OptimizerCopyRefused
            source_scope = Q(dataset_id__in=[])
            for source_dataset in source_datasets:
                source_scope |= Q(
                    dataset_id=source_dataset.id,
                    dataset__organization_id=source_dataset.organization_id,
                    dataset__workspace_id=source_dataset.workspace_id,
                    dataset__deleted=False,
                )
            source_prompts = RunPrompter.no_workspace_objects.filter(
                source_scope, deleted=False
            )

            if not new_dataset_name:
                new_dataset_name = experiment_dataset.name

            try:
                validate_dataset_name_unique(new_dataset_name, _org)
            except Exception as validation_err:
                return self._gm.bad_request(str(validation_err.detail[0]))

            dataset_serializer = DatasetSerializer(
                data={
                    "id": uuid.uuid4(),
                    "name": new_dataset_name,
                    "organization": _org.id,
                    "model_type": model_type,
                    "user": request.user.id,
                }
            )

            if not dataset_serializer.is_valid():
                return self._gm.bad_request(parse_serialized_errors(dataset_serializer))

            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row_entry = log_and_deduct_cost_for_resource_request(
                    organization=_org,
                    api_call_type=APICallTypeChoices.DATASET_ADD.value,
                    workspace=getattr(request, "workspace", None),
                )
                refusal = dataset_add_refusal(call_log_row_entry)
                if refusal is not None:
                    return refusal
                call_log_row_entry.status = APICallStatusChoices.SUCCESS.value
                call_log_row_entry.save()

            def resolve_run_prompt(column):
                if not column.source_id:
                    raise OptimizerCopyRefused
                if column.dataset_id == experiment.snapshot_dataset_id:
                    # Copied columns retain the original Column ID as provenance,
                    # not the ID of its executable RunPrompter configuration.
                    original_column = Column.no_workspace_objects.filter(
                        source_scope,
                        id=column.source_id,
                        dataset_id=experiment.dataset_id,
                        deleted=False,
                    ).first()
                    if original_column is not None:
                        if (
                            original_column.source != SourceChoices.RUN_PROMPT.value
                            or not original_column.source_id
                        ):
                            raise OptimizerCopyRefused
                        prompt = source_prompts.get(
                            id=original_column.source_id,
                            dataset_id=experiment.dataset_id,
                        )
                        input_ids = Column.no_workspace_objects.filter(
                            source_scope,
                            dataset_id=experiment.dataset_id,
                            id__in=optimizer_column_references(prompt.messages),
                            deleted=False,
                        ).values_list("id", flat=True)
                        snapshot_inputs = dict(
                            Column.no_workspace_objects.filter(
                                source_scope,
                                dataset_id=experiment.snapshot_dataset_id,
                                source_id__in=[str(input_id) for input_id in input_ids],
                                deleted=False,
                            ).values_list("source_id", "id")
                        )
                        # Use captured input cells and keep the source prompt intact.
                        return prompt, remap_optimizer_messages(
                            prompt.messages, snapshot_inputs
                        )
                # Legacy columns and prompts created directly in the snapshot
                # already carry a RunPrompter ID.
                prompt = source_prompts.get(id=column.source_id)
                return prompt, prompt.messages

            def handle_run_prompt(column, dataset):
                source_run_prompter, messages = resolve_run_prompt(column)

                run_prompt_obj = RunPrompter.objects.create(
                    dataset=dataset,
                    **{
                        **model_to_dict(
                            source_run_prompter,
                            # A copy starts with no queued selection of its own.
                            exclude=[
                                "id",
                                "dataset",
                                "organization",
                                "workspace",
                                "tools",
                                "queued_row_ids",
                                "queued_request_id",
                                "status",
                            ],
                        ),
                        "messages": messages,
                        "status": sanitize_copied_column_status(
                            source_run_prompter.status
                        ),
                        "organization": dataset.organization,
                        "workspace": dataset.workspace,
                    },
                )

                run_prompt_obj.tools.set(source_run_prompter.tools.all())

                run_prompt_obj.save()
                return run_prompt_obj.id

            # The copy holds the scores and is a dataset evaluation. With the
            # experiment's id and status, execute_evaluation would pick it up
            # and score the source experiment again.
            scored_copy = {"status": StatusType.COMPLETED.value, "source_id": ""}

            def handle_experiment_evaluation(source_id, dataset):
                try:
                    # Extract the actual UserEvalMetric ID from the source_id
                    if "-sourceid-" in str(source_id):
                        actual_id = str(source_id).split("-sourceid-")[1]
                    else:
                        actual_id = str(source_id)

                    # Validate that actual_id is a valid UUID
                    try:
                        uuid.UUID(actual_id)
                    except ValueError:
                        logger.error(
                            f"Invalid UUID format for actual_id {actual_id} from source_id {source_id}"
                        )
                        return None

                    # Check if the UserEvalMetric exists
                    try:
                        source_eval_metric = UserEvalMetric.objects.get(id=actual_id)
                    except UserEvalMetric.DoesNotExist:
                        logger.error(
                            f"UserEvalMetric with id {actual_id} does not exist for source_id {source_id}"
                        )
                        return None

                    # Create new UserEvalMetric
                    new_eval_metric = UserEvalMetric.objects.create(
                        dataset=dataset,
                        **{
                            **model_to_dict(
                                source_eval_metric,
                                exclude=[
                                    "id",
                                    "dataset",
                                    "organization",
                                    "workspace",
                                    "config",
                                    "template",
                                    "pinned_version",
                                    "eval_group",
                                    "user",
                                ],
                            ),
                            "organization": dataset.organization,
                            "workspace": dataset.workspace,
                            "template": source_eval_metric.template,
                            "pinned_version_id": source_eval_metric.pinned_version_id,
                            "eval_group_id": source_eval_metric.eval_group_id,
                            "config": source_eval_metric.config,
                            "user": request.user,
                            **scored_copy,
                        },
                    )
                    return new_eval_metric.id
                except Exception as e:
                    logger.error(
                        f"Error handling experiment evaluation for source_id {source_id}: {str(e)}"
                    )
                    return None

            def handle_evaluation(source_id, dataset):
                try:
                    # Validate that source_id is a valid UUID
                    try:
                        uuid.UUID(str(source_id))
                    except ValueError:
                        logger.error(f"Invalid UUID format for source_id {source_id}")
                        return None

                    # Check if the UserEvalMetric exists
                    try:
                        source_eval_metric = UserEvalMetric.objects.get(id=source_id)
                    except UserEvalMetric.DoesNotExist:
                        logger.error(
                            f"UserEvalMetric with id {source_id} does not exist"
                        )
                        return None

                    # Create new UserEvalMetric
                    new_eval_metric = UserEvalMetric.objects.create(
                        dataset=dataset,
                        **{
                            **model_to_dict(
                                source_eval_metric,
                                exclude=[
                                    "id",
                                    "dataset",
                                    "organization",
                                    "workspace",
                                    "config",
                                    "template",
                                    "pinned_version",
                                    "eval_group",
                                    "user",
                                ],
                            ),
                            "organization": dataset.organization,
                            "workspace": dataset.workspace,
                            "template": source_eval_metric.template,
                            "pinned_version_id": source_eval_metric.pinned_version_id,
                            "eval_group_id": source_eval_metric.eval_group_id,
                            "config": source_eval_metric.config,
                            "user": request.user,
                            **scored_copy,
                        },
                    )
                    return new_eval_metric.id
                except Exception as e:
                    logger.error(
                        f"Error handling evaluation for source_id {source_id}: {str(e)}"
                    )
                    return None

            source_handlers = {
                SourceChoices.EVALUATION.value: handle_evaluation,
                SourceChoices.EXPERIMENT_EVALUATION.value: handle_experiment_evaluation,
            }

            # experiment_columns = experiment_dataset.columns.all()
            columns_in_experiment = list(experiment_dataset.columns.all())
            user_eval_metric = list(experiment.user_eval_template_ids.all())
            total_columns = []
            for metric in user_eval_metric:
                runner = EvaluationRunner(
                    user_eval_metric_id=metric.id,
                    is_only_eval=True,
                    format_output=True,
                    source_id=metric.template.id,
                    source="experiment",
                    source_configs={"dataset_id": str(experiment_dataset.id)},
                )
                user_eval = UserEvalMetric.objects.get(id=metric.id)
                cols_used = runner._get_all_column_ids_being_used(
                    user_eval_metric=user_eval
                )
                total_columns.extend([col_id for col_id in cols_used if col_id])

            if experiment.column:
                total_columns.append(str(experiment.column.id))
            if (
                experiment.column
                and experiment.column.source == SourceChoices.RUN_PROMPT.value
            ):
                _, messages = resolve_run_prompt(experiment.column)
                total_columns.extend(
                    str(column_id)
                    for column_id in optimizer_column_references(messages)
                )

            valid_total_columns = [s for s in total_columns if self.is_valid_uuid4(s)]

            columns_in_datasets = list(
                Column.no_workspace_objects.filter(
                    source_scope,
                    id__in=valid_total_columns,  # Convert UUIDs to strings
                    deleted=False,
                    dataset_id=experiment.snapshot_dataset_id or experiment.dataset_id,
                ).order_by("created_at")
            )
            experiment_columns = list(
                {
                    column.id: column
                    for column in columns_in_experiment + columns_in_datasets
                }.values()
            )
            source_column_ids = {column.id for column in experiment_columns}
            admitted_column_ids = set(
                Column.no_workspace_objects.filter(
                    source_scope, id__in=source_column_ids, deleted=False
                ).values_list("id", flat=True)
            )
            if admitted_column_ids != source_column_ids:
                raise OptimizerCopyRefused
            experiment_columns = [
                experiment_column
                for experiment_column in experiment_columns
                if not experiment_column.name.endswith("reason")
            ]
            column_id_mapping = {}
            row_id_mapping = {}
            row_order = 0
            column_order = []
            column_config = {}

            try:
                new_dataset = dataset_serializer.save(
                    workspace=getattr(request, "workspace", None)
                )
            except Exception:
                transaction.set_rollback(True)
                return self._gm.bad_request(
                    get_error_message("FAILED_TO_CREATE_DATASET_FROM_EXP")
                )

            for column in experiment_columns:
                new_column_id = uuid.uuid4()
                column_id_mapping[str(column.id)] = str(new_column_id)

                # Handle source_id with proper error handling
                source_id = None
                if column.source in [
                    SourceChoices.RUN_PROMPT.value,
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                ]:
                    try:
                        if column.source == SourceChoices.RUN_PROMPT.value:
                            source_id = handle_run_prompt(column, new_dataset)
                        else:
                            source_id = source_handlers[column.source](
                                column.source_id, new_dataset
                            )
                        if source_id is None:
                            logger.warning(
                                f"Source handler returned None for column {column.name} with source {column.source} and source_id {column.source_id}"
                            )
                    except (OptimizerCopyRefused, RunPrompter.DoesNotExist):
                        raise
                    except Exception as e:
                        logger.error(
                            f"Error calling source handler for column {column.name}: {str(e)}"
                        )
                        source_id = None

                new_column = Column.objects.create(
                    id=new_column_id,
                    dataset=new_dataset,
                    source=(
                        column.source
                        if column.source
                        not in [SourceChoices.EXPERIMENT_EVALUATION.value]
                        else SourceChoices.EVALUATION.value
                    ),
                    source_id=source_id,
                    status=sanitize_copied_column_status(column.status),
                    **{
                        k: v
                        for k, v in model_to_dict(column).items()
                        if k not in ["id", "dataset", "source_id", "source", "status"]
                    },
                )
                column_order.append(str(new_column.id))
                column_config[str(new_column.id)] = {
                    "is_visible": True,
                    "is_frozen": None,
                }

                logger.info(f"Created column: {column.name}")

            for column in experiment_columns:
                if column.source == SourceChoices.RUN_PROMPT.value:
                    new_column = Column.objects.get(
                        id=column_id_mapping[str(column.id)], dataset=new_dataset
                    )
                    if not new_column.source_id:
                        raise OptimizerCopyRefused
                    run_prompt_col = RunPrompter.no_workspace_objects.get(
                        id=new_column.source_id,
                        dataset=new_dataset,
                        organization_id=new_dataset.organization_id,
                        workspace_id=new_dataset.workspace_id,
                    )
                    new_messages = remap_optimizer_messages(
                        run_prompt_col.messages, column_id_mapping
                    )
                    if not prompt_columns_belong_to_dataset(new_messages, new_dataset):
                        raise OptimizerCopyRefused
                    run_prompt_col.messages = new_messages
                    run_prompt_col.save(update_fields=["messages"])

                elif column.source in [
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                ]:
                    new_col = Column.objects.get(id=column_id_mapping[str(column.id)])
                    if new_col.source_id is None:
                        # The evaluation was removed; its scores are still copied.
                        continue
                    user_eval_col = UserEvalMetric.objects.get(id=new_col.source_id)
                    try:
                        user_eval_col.config = _copied_eval_config(
                            user_eval_col.config,
                            column_id_mapping,
                            # "<variant>-<output column>-sourceid-<evaluation>"
                            str(column.source_id).split("-sourceid-")[0][-36:],
                        )
                    except KeyError:
                        # It reads something the copy does not have, so it cannot
                        # run there: keep the scores without the evaluation.
                        user_eval_col.delete()
                        new_col.source_id = None
                        new_col.save(update_fields=["source_id"])
                        continue
                    user_eval_col.save()

            for column in experiment_columns:
                for cell in column.cell_set.filter(
                    deleted=False, row__deleted=False, column__deleted=False
                ):
                    if cell.row.deleted is False and cell.column.deleted is False:
                        if str(cell.row.id) not in row_id_mapping:
                            new_row_id = uuid.uuid4()
                            row_id_mapping[str(cell.row.id)] = str(new_row_id)
                            Row.objects.create(
                                id=new_row_id, dataset=new_dataset, order=row_order
                            )
                            row_order += 1

                        Cell.objects.create(
                            id=uuid.uuid4(),
                            row_id=row_id_mapping[str(cell.row.id)],
                            column_id=column_id_mapping[str(cell.column.id)],
                            dataset=new_dataset,
                            status=sanitize_copied_cell_status(cell.status),
                            **{
                                k: v
                                for k, v in model_to_dict(cell).items()
                                if k not in ["id", "row", "column", "dataset", "status"]
                            },
                        )

            get_recommendations(new_dataset)
            new_dataset.column_order = column_order
            new_dataset.column_config = column_config
            new_dataset.save(update_fields=["column_order", "column_config"])
            return self._gm.success_response(f"{new_dataset.name} has been created.")

        except (OptimizerCopyRefused, RunPrompter.DoesNotExist):
            transaction.set_rollback(True)
            return self._gm.not_found("Column or dataset not found")
        except Exception as e:
            transaction.set_rollback(True)
            logger.error(traceback.format_exc())
            traceback.print_exc()
            logger.exception(f"Error in creating the dataset from experiment: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_DATASET_FROM_EXP")
            )

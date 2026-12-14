import asyncio
import json
import random
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import structlog
from django.db import transaction

from accounts.models.organization import Organization
from model_hub.utils.compare_cleanup import (
    sweep_local_compare_root,
    sweep_remote_compare_prefixes,
)

# Activity-aware stub: invocations raise a Temporal non-retryable
# ApplicationError (these tasks run inside Temporal evaluation activities).
from tfc.ee_stub import _ee_activity_stub as _ee_stub

try:
    from ee.agenthub.eval_recommendation.eval_recommendation import (
        EvalRecommender,
    )
    from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (
        SyntheticDataAgent,
    )
except ImportError:
    EvalRecommender = _ee_stub("EvalRecommender")
    SyntheticDataAgent = _ee_stub("SyntheticDataAgent")
from tfc.telemetry import wrap_for_thread

logger = structlog.get_logger(__name__)
from model_hub.models.choices import (
    CellStatus,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    Files,
    KnowledgeBaseFile,
    Row,
)
from model_hub.serializers.develop_dataset import ColumnSerializer
from model_hub.utils.kb_helpers import is_kb_deleted_or_cancelled
from model_hub.utils.kb_indexer import KB_TABLE_NAME, KBIndexer
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from tfc.temporal import temporal_activity
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices

try:
    from ee.usage.utils.usage_entries import (
        count_text_tokens,
        log_and_deduct_cost_for_api_request,
    )
except ImportError:
    count_text_tokens = None
    log_and_deduct_cost_for_api_request = None


def run_generate_new_rows_test(
    dataset_id: str,
    num_rows_to_generate: int,
    sample_size: int = 10,
    dataset_description="",
    dataset_objective="",
):
    """
    A unified preprocessor function to prepare data and then call the
     `generate_new_rows` task for testing purposes.
    """
    logger.info(f"--- Starting Test for Dataset ID: {dataset_id} ---")
    # 1. Fetch Dataset and Columns
    try:
        dataset = Dataset.objects.get(id=dataset_id)
        total_columns = Column.objects.filter(dataset=dataset, deleted=False).exclude(
            source__in=[
                SourceChoices.EXPERIMENT.value,
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
            ]
        )
        logger.info(
            f"Found dataset: '{dataset.name}' with {len(total_columns)} columns."
        )
    except Dataset.DoesNotExist:
        logger.info(f"ERROR: Dataset with ID {dataset_id} not found.")
        return

    # 2. Create new empty Row objects to be populated
    existing_row_count = len(Row.objects.filter(dataset=dataset, deleted=False))
    new_rows_to_create = []

    for i in range(num_rows_to_generate):
        new_rows_to_create.append(Row(dataset=dataset, order=existing_row_count + i))

    Row.objects.bulk_create(new_rows_to_create)
    new_rows_id = [str(row.id) for row in new_rows_to_create]
    logger.info(f"Successfully created {len(new_rows_id)} new empty rows.")

    # 3. Prepare `validated_data` dictionary
    validated_data = {
        "dataset": {
            "description": dataset_description,
            "objective": dataset_objective,
            "patterns": "",
        },
        "num_rows": num_rows_to_generate,
    }
    gen_columns = ColumnSerializer(data=total_columns, many=True)
    gen_columns.is_valid()
    # 4. Sanitize column definitions for the agent
    gen_columns_serialized = []
    for col in gen_columns.data:
        description = col.get("description")
        if not description:
            description = f"Generate a plausible value for the column named '{col.get('name')}' which is part of a dataset described as: {dataset_description}"

        clean_col = {
            "name": col.get("name", ""),
            "data_type": col.get("data_type", ""),
            "description": description,
        }
        gen_columns_serialized.append(clean_col)
    logger.info("Sanitized column definitions for the agent.")

    # 5. Call the actual task
    logger.info(
        f"\nCalling `generate_new_rows` task to populate {num_rows_to_generate} rows..."
    )
    try:
        generate_new_rows(
            dataset_id,
            validated_data,
            gen_columns_serialized,
            new_rows_id,
            sample_size_reference_data=sample_size,
        )
        logger.info("\n--- Task Finished Successfully ---")
        logger.info("Check the database for the newly populated rows.")
    except Exception as e:
        logger.error("\n--- ERROR during task execution ---")
        logger.error(f"An error occurred: {e}")


@temporal_activity(time_limit=3600, queue="tasks_xl")
def generate_new_rows(
    dataset_id, validated_data, gen_columns, new_rows_id, sample_size_reference_data=5
):
    agent = SyntheticDataAgent()
    dataset = Dataset.objects.get(id=dataset_id)
    total_columns = Column.objects.filter(dataset=dataset, deleted=False).exclude(
        source__in=[
            SourceChoices.EXPERIMENT.value,
            SourceChoices.EXPERIMENT_EVALUATION.value,
            SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
        ]
    )
    all_rows = Row.objects.filter(dataset=dataset, deleted=False).exclude(
        id__in=new_rows_id
    )
    # if all_rows.count() > sample_size_reference_data:
    #     sampled_row_ids = random.sample(
    #         list(all_rows.values_list("id", flat=True)), sample_size_reference_data
    #     )
    # else:
    sampled_row_ids = list(all_rows.values_list("id", flat=True))

    if len(gen_columns) > 0:
        payload = {
            "requirements": {
                "Dataset Name": dataset.name,
                "Dataset Description": validated_data["dataset"]["description"],
                "Objective": validated_data["dataset"]["objective"],
                "patterns": validated_data["dataset"]["patterns"],
            },
            "constraints": [
                {
                    "field": col.get("name"),
                    "type": col.get("data_type"),
                    "content": col.get("description", ""),
                    **(
                        {"min length": col["min_length"]}
                        if col.get("min_length") is not None
                        else {}
                    ),
                    **(
                        {"max length": col["max_length"]}
                        if col.get("max_length") is not None
                        else {}
                    ),
                    **(
                        {"values": col["values"]}
                        if col.get("values") is not None
                        else {}
                    ),
                }
                for col in gen_columns
            ],
            "schema": {col["name"]: {"type": col["data_type"]} for col in gen_columns},
            "batch_size": validated_data["num_rows"],
            "reference_data": {
                col.name: [
                    cell.value
                    for cell in Cell.objects.filter(
                        column__name=col.name,
                        dataset=dataset,
                        row__id__in=sampled_row_ids,  # foreign key mapping to get row from sampled row ids
                    )
                ]
                for col in total_columns
            },
        }

        logger.info(f"payload: {payload}")

        synthetic_df = agent.generate_and_validate(payload)

        for col in total_columns:
            for i in range(validated_data["num_rows"]):
                try:
                    value = synthetic_df.iloc[i][col.name]
                except KeyError:
                    value = ""

                # using get_or_create to avoid having to create cells every time we create rows
                cell, _ = Cell.objects.get_or_create(
                    dataset=dataset,
                    column=col,
                    row_id=new_rows_id[i],
                )
                if isinstance(value, np.generic):
                    value = value.item()

                cell.value = value
                cell.status = CellStatus.PASS.value
                cell.save()

            col.status = StatusType.COMPLETED.value
            col.save()

    else:
        logger.info("ADDING EMPTY VALUES FOR NEW ROWS")
        for col in total_columns:
            for i in range(validated_data["num_rows"]):
                # using get_or_create to avoid having to create cells every time we create rows
                cell, _ = Cell.objects.get_or_create(
                    dataset=dataset,
                    column=col,
                    row_id=new_rows_id[i],
                )

                cell.value = ""
                cell.status = CellStatus.PASS.value
                cell.save()

            col.status = StatusType.COMPLETED.value
            col.save()


@temporal_activity(time_limit=3600, queue="tasks_xl")
def generate_new_columns(
    dataset_id,
    row_ids,
    validated_data,
    new_columns_required_info,
    new_column_db_model_ids,
    gen_columns,
    max_order,
):
    agent = SyntheticDataAgent()
    dataset = Dataset.objects.get(id=dataset_id)
    rows = Row.objects.filter(id__in=row_ids)
    new_column_db_models = list(Column.objects.filter(id__in=new_column_db_model_ids))
    total_columns = Column.objects.filter(dataset=dataset, deleted=False).exclude(
        source__in=[
            SourceChoices.EXPERIMENT.value,
            SourceChoices.EXPERIMENT_EVALUATION.value,
            SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
        ]
    )
    payload = {
        "requirements": {
            "Dataset Name": dataset.name,
            "Dataset Description": validated_data["dataset"]["description"],
            "Objective": validated_data["dataset"]["objective"],
            "patterns": validated_data["dataset"]["patterns"],
        },
        "constraints": [
            {
                "field": col.get("name"),
                "type": col.get("data_type"),
                "content": col.get("description", ""),
                **(
                    {"min length": col["min_length"]}
                    if col.get("min_length") is not None
                    else {}
                ),
                **(
                    {"max length": col["max_length"]}
                    if col.get("max_length") is not None
                    else {}
                ),
                **({"values": col["values"]} if col.get("values") is not None else {}),
            }
            for col in new_columns_required_info
        ],
        "schema": {
            col["name"]: {"type": col["data_type"]} for col in new_columns_required_info
        },
        "reference_data": {
            col.name: [
                cell.value
                for cell in Cell.objects.filter(
                    column__name=col.name,
                    dataset=dataset,
                    row__id__in=row_ids,  # foreign key mapping to get row from sampled row ids
                )
            ]
            for col in total_columns
            if col not in new_column_db_models
        },
        "batch_size": max_order,
    }

    # logger.info(f"payload: {payload}")

    synthetic_columns = asyncio.run(agent.generate_column_data(payload))

    for row_index, row in enumerate(rows):
        for col in new_column_db_models:
            try:
                value = synthetic_columns.iloc[row_index][col.name]
                # weird bug with model generating arrays for booleans, temp fix
                if isinstance(value, np.generic):
                    value = value.item()
            except KeyError:
                value = ""

            cell = Cell.objects.get(dataset=dataset, column=col, row=row)
            cell.value = value
            cell.status = CellStatus.PASS.value
            cell.save()


def _dataset_knowledge_base_id(kb_id, dataset_id, organization_id):
    """Return ``kb_id`` as a string if the dataset's workspace can use it.

    Checks against the dataset's stored organization and workspace, since the
    knowledge base may have been deleted or moved after the job was queued.
    Returns ``None`` when no knowledge base was selected and raises
    ``KnowledgeBaseUnavailable`` when the selected one cannot be used.
    """
    if not kb_id:
        return None

    from model_hub.services.knowledge_base_scope import (
        KnowledgeBaseUnavailable,
        resolve_scoped_knowledge_base,
    )

    dataset = Dataset.no_workspace_objects.filter(
        id=dataset_id,
        organization_id=organization_id,
    ).first()
    if dataset is None:
        raise KnowledgeBaseUnavailable()
    kb = resolve_scoped_knowledge_base(
        kb_id,
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
    )
    return str(kb.pk)


# dataset_config key holding why the last synthetic generation failed. The
# dataset table response returns dataset_config, and the data tab shows it.
SYNTHETIC_GENERATION_ERROR_KEY = "synthetic_generation_error"

# The only reasons the data tab may show. An exception's own text can carry
# internal detail (hosts, queries, provider responses), so it is never stored.
SYNTHETIC_GENERATION_FAILED = "generation_failed"
SYNTHETIC_USAGE_LIMIT_REACHED = "usage_limit_reached"
SYNTHETIC_USAGE_NOT_RECORDED = "usage_not_recorded"
SYNTHETIC_KNOWLEDGE_BASE_UNAVAILABLE = "knowledge_base_unavailable"
SYNTHETIC_GENERATION_FAILURE_MESSAGES = {
    SYNTHETIC_GENERATION_FAILED: "Generation failed; try again or contact support",
    SYNTHETIC_USAGE_LIMIT_REACHED: (
        "Your plan's synthetic data generation limit has been reached. "
        "Upgrade your plan or try again in the next billing period."
    ),
    SYNTHETIC_USAGE_NOT_RECORDED: (
        "Usage for this generation could not be recorded for your "
        "organization. Check your plan and credits, then try again."
    ),
    SYNTHETIC_KNOWLEDGE_BASE_UNAVAILABLE: (
        "The selected knowledge base is no longer available in this "
        "workspace. Choose another knowledge base, then try again."
    ),
}


class SyntheticGenerationFailure(ValueError):
    """A synthetic generation failure the user can act on, named by ``code``."""

    def __init__(self, code, detail=""):
        super().__init__(detail or code)
        self.code = code


def _synthetic_generation_failure(error):
    """The fixed code and message the data tab shows for ``error``."""
    from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable

    if isinstance(error, KnowledgeBaseUnavailable):
        code = SYNTHETIC_KNOWLEDGE_BASE_UNAVAILABLE
        return {"code": code, "message": SYNTHETIC_GENERATION_FAILURE_MESSAGES[code]}
    code = getattr(error, "code", None)
    if (
        not isinstance(error, SyntheticGenerationFailure)
        or code not in SYNTHETIC_GENERATION_FAILURE_MESSAGES
    ):
        code = SYNTHETIC_GENERATION_FAILED
    return {"code": code, "message": SYNTHETIC_GENERATION_FAILURE_MESSAGES[code]}


def _synthetic_generation_max_attempts(info):
    """How many attempts Temporal makes for this activity; 0 means unlimited."""
    policy = getattr(info, "retry_policy", None)
    if policy is not None:
        return policy.maximum_attempts
    # The policy the drop-in workflow gives this activity.
    from tfc.temporal.drop_in.workflow import TaskRunnerInput, _resolve_retry_policy

    metadata = create_synthetic_dataset._metadata
    return _resolve_retry_policy(
        TaskRunnerInput(
            activity_name=create_synthetic_dataset._activity_name,
            args=[],
            kwargs={},
            max_retries=metadata.get("max_retries"),
            retry_delay=metadata.get("retry_delay"),
        )
    ).maximum_attempts


def _is_final_synthetic_generation_attempt(error):
    """Whether ``error`` ends the run instead of being retried.

    Outside a Temporal activity nothing retries the call, so it is final. A
    non-retryable error, or one the retry policy names, is final on any
    attempt.
    """
    from temporalio import activity
    from temporalio.exceptions import ApplicationError

    from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable

    if not activity.in_activity():
        return True
    # A knowledge base that cannot be used stays unusable on every retry.
    if isinstance(error, KnowledgeBaseUnavailable):
        return True
    if isinstance(error, ApplicationError) and error.non_retryable:
        return True
    info = activity.info()
    policy = getattr(info, "retry_policy", None)
    error_type = (
        error.type if isinstance(error, ApplicationError) else type(error).__name__
    )
    if policy is not None and error_type in (policy.non_retryable_error_types or ()):
        return True
    max_attempts = _synthetic_generation_max_attempts(info)
    return bool(max_attempts) and info.attempt >= max_attempts


def _set_synthetic_generation_error(dataset_id, request_uuid, failure):
    """Record why synthetic generation failed, or clear it when ``failure`` is None.

    ``failure`` is a ``{"code", "message"}`` dict from
    ``_synthetic_generation_failure``. The dataset row is locked while the
    request is checked, so a run that a newer request has replaced cannot
    write over the newer run's state.
    """
    with transaction.atomic():
        # The workspace-scoped manager can join nullable relations, which
        # Postgres cannot lock; the id already names the dataset.
        dataset = Dataset.no_workspace_objects.select_for_update(of=("self",)).get(
            id=dataset_id
        )
        if request_uuid and not SyntheticTaskManager().is_latest_request(
            str(dataset_id), request_uuid
        ):
            return
        dataset_config = (
            dict(dataset.dataset_config)
            if isinstance(dataset.dataset_config, dict)
            else {}
        )
        if failure is None:
            if SYNTHETIC_GENERATION_ERROR_KEY not in dataset_config:
                return
            del dataset_config[SYNTHETIC_GENERATION_ERROR_KEY]
        else:
            dataset_config[SYNTHETIC_GENERATION_ERROR_KEY] = {
                **failure,
                "request_id": request_uuid,
            }
        dataset.dataset_config = dataset_config
        dataset.save(update_fields=["dataset_config"])


def clear_synthetic_generation_error(dataset_id, request_uuid):
    """Remove the recorded failure reason while ``request_uuid`` is the latest."""
    _set_synthetic_generation_error(dataset_id, request_uuid, None)


@temporal_activity(time_limit=3600 * 12, queue="tasks_xl")
def create_synthetic_dataset(
    validated_data,
    dataset_id,
    organization_id,
    creating_synthetic_dataset,
    request_uuid=None,
):
    try:
        organization = Organization.objects.get(id=organization_id)
        # Check the knowledge base before any task state, agent or retrieval.
        kb_id = _dataset_knowledge_base_id(
            validated_data.get("kb_id"), dataset_id, organization.id
        )

        # If no request_uuid provided, try to get it from the task manager
        task_manager = SyntheticTaskManager()
        if not request_uuid:
            request_uuid = task_manager.start_task(str(dataset_id))

        # A new run, or a retry of this one, must not show the last failure.
        _set_synthetic_generation_error(dataset_id, request_uuid, None)

        from tfc.constants.api_calls import APICallTypeChoices

        try:
            from ee.usage.schemas.event_types import BillingEventType
        except ImportError:
            BillingEventType = None
        try:
            from ee.usage.services.metering import check_usage
        except ImportError:
            check_usage = None

        if check_usage is not None and BillingEventType is not None:
            _usage_check = check_usage(
                str(organization.id), BillingEventType.SYNTHETIC_DATA_GENERATION
            )
            if not _usage_check.allowed:
                raise SyntheticGenerationFailure(
                    SYNTHETIC_USAGE_LIMIT_REACHED,
                    _usage_check.reason or "Usage limit exceeded",
                )

        agent = SyntheticDataAgent(dataset_id=dataset_id, request_uuid=request_uuid)

        dataset = Dataset.objects.get(id=dataset_id)
        payload = {
            "requirements": {
                "Dataset Name": validated_data["dataset"]["name"],
                "Dataset Description": validated_data["dataset"]["description"],
                "Objective": validated_data["dataset"]["objective"],
                "patterns": validated_data["dataset"]["patterns"],
            },
            "constraints": [
                {
                    **{
                        "field": col["name"],
                        "type": col["data_type"],
                        "content": col["description"],
                        **(
                            {"min length": col["min_length"]}
                            if "min_length" in col
                            else {}
                        ),
                        **(
                            {"max length": col["max_length"]}
                            if "max_length" in col
                            else {}
                        ),
                    },
                    **col,
                }
                for col in validated_data["columns"]
            ],
            "schema": {
                col["name"]: {"type": col["data_type"]}
                for col in validated_data["columns"]
            },
            "batch_size": validated_data["num_rows"],
        }
        if kb_id:
            indexer = KBIndexer()
            doc_ids = indexer.get_subset_kb_id(
                validated_data["dataset"]["description"], kb_id
            )
            doc_ids = [str(u) for u in doc_ids]
            if doc_ids:
                payload.update(
                    {
                        "knowledge_base": {
                            "table_name": KB_TABLE_NAME,
                            "kb_id": kb_id,
                            "doc_ids": doc_ids,
                        }
                    }
                )

        logger.info(f"payload: {payload}")

        synthetic_df = agent.generate_and_validate(payload)
        if not agent.should_continue():
            return
        tik_total_tokens = 0
        for col in synthetic_df.columns:
            for value in synthetic_df[col]:
                tik_total_tokens += (
                    count_text_tokens(str(value)) if count_text_tokens else 0
                )

        rows = list(Row.objects.filter(dataset=dataset))

        if len(rows) < synthetic_df.shape[0]:
            logger.error(
                f"Not enough rows in the database. Need {synthetic_df.shape[0]} rows, but only have {len(rows)}."
            )
            # remove extra rows from synthetic_df if there are not enough rows in the database
            synthetic_df = synthetic_df.iloc[: len(rows)]
            # raise ValueError(
            #     f"Not enough rows in database. Expected {synthetic_df.shape[0]} but found {len(rows)}"
            # )
        synthetic_df = synthetic_df.astype(str)
        for column_name in synthetic_df.columns:
            try:
                column = Column.objects.get(
                    name=column_name,
                    dataset=dataset,
                )

                for df_index in range(min(synthetic_df.shape[0], len(rows))):
                    try:
                        value = synthetic_df.iloc[df_index][column_name]

                        cell = Cell.objects.get(
                            dataset=dataset, column=column, row=rows[df_index]
                        )

                        cell.value = value
                        cell.status = CellStatus.PASS.value
                        cell.save()
                    except Exception as row_error:
                        logger.error(
                            f"Error processing row {df_index} for column {column_name}: {str(row_error)}"
                        )
                        continue

                column.status = StatusType.COMPLETED.value
                column.save()
            except Column.DoesNotExist:
                logger.error(f"Column {column_name} does not exist in the database")
                continue
            except Exception as col_error:
                logger.error(f"Error processing column {column_name}: {str(col_error)}")
                continue
        agent.update_current_creation(100.0)

        recommendations = EvalRecommender(dataset_id=dataset_id).recommend_evals()
        recommend_evals = recommendations.get("recommended_evals", [])
        (
            recommend_evals.append("Deterministic Evals")
            if "Deterministic Evals" not in recommend_evals
            else recommend_evals
        )
        dataset.dataset_config.update({"eval_recommendations": recommend_evals})
        dataset.save()

        if creating_synthetic_dataset:
            api_call_type = APICallTypeChoices.SYNTHETIC_DATA_GENERATION.value
            is_futureagi_eval = False
            api_call_config = {
                "reference_id": "",
                "is_futureagi_eval": is_futureagi_eval,
                "input_tokens": int(tik_total_tokens),
            }

            if log_and_deduct_cost_for_api_request is not None:
                api_call_log_row = log_and_deduct_cost_for_api_request(
                    organization,
                    api_call_type,
                    config=api_call_config,
                    source="synthetic_dataset",
                    workspace=dataset.workspace,
                )

                if not api_call_log_row:
                    raise SyntheticGenerationFailure(
                        SYNTHETIC_USAGE_NOT_RECORDED,
                        "API call not allowed : Error validating the api call.",
                    )

                if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
                    raise SyntheticGenerationFailure(
                        SYNTHETIC_USAGE_NOT_RECORDED,
                        f"API call not allowed : {api_call_log_row.status}",
                    )

            # Dual-write: emit usage event for new billing system (cost-based)
            try:
                try:
                    from ee.usage.schemas.events import UsageEvent
                except ImportError:
                    UsageEvent = None
                try:
                    from ee.usage.services.config import BillingConfig
                except ImportError:
                    BillingConfig = None
                try:
                    from ee.usage.services.emitter import emit
                except ImportError:
                    emit = None
                try:
                    from ee.usage.utils.event_properties import llm_usage_properties
                except ImportError:
                    llm_usage_properties = lambda obj: {}

                actual_cost = getattr(agent, "cost", {}).get("total_cost") or 0
                if not actual_cost and hasattr(agent, "llm"):
                    actual_cost = getattr(agent.llm, "cost", {}).get("total_cost") or 0
                credits = 0
                if BillingConfig is not None:
                    credits = BillingConfig.get().calculate_ai_credits(actual_cost)

                if emit is not None and UsageEvent is not None:
                    emit(
                        UsageEvent(
                            org_id=str(organization.id),
                            event_type=api_call_type,
                            amount=credits,
                            properties={
                                "source": "synthetic_dataset",
                                "source_id": str(dataset.id),
                                "raw_cost_usd": str(actual_cost),
                                **llm_usage_properties(agent),
                            },
                        )
                    )
            except Exception:
                pass  # Metering failure must not break the action

    except Exception as e:
        # The exception text can hold internal detail, so log its type only.
        failure = _synthetic_generation_failure(e)
        logger.error(
            "synthetic_generation_failed",
            dataset_id=str(dataset_id),
            request_uuid=request_uuid,
            error_type=type(e).__name__,
            failure_code=failure["code"],
        )
        try:
            # Dataset has no status field, so keep the reason where the data
            # tab reads it. A failure Temporal will retry is not the run's
            # outcome yet, so the data tab keeps showing generation.
            if _is_final_synthetic_generation_attempt(e):
                _set_synthetic_generation_error(dataset_id, request_uuid, failure)
        except Exception as inner_e:  # noqa: BLE001 - the original failure is re-raised below
            logger.error(
                "synthetic_generation_failure_record_failed",
                error_type=type(inner_e).__name__,
            )
        raise e


def _file_metadata_with_error(metadata, error):
    """Return a file's metadata with ``error`` set, as the JSON string the files view reads."""
    meta = metadata or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return json.dumps({**meta, "error": error[:10000]})


def remove_from_kb(deleted_files, kb_file_id, org_id):
    try:
        futures = []
        result = []
        kb_file = KnowledgeBaseFile.all_objects.get(id=kb_file_id)
        with ThreadPoolExecutor(max_workers=5) as executor:
            for file in deleted_files:
                indexer = KBIndexer()
                # Wrap function with OTel context propagation for thread safety
                wrapped_remove_chunks = wrap_for_thread(indexer.remove_chunks_from_kb)
                futures.append(
                    executor.submit(wrapped_remove_chunks, file, kb_file.id, org_id)
                )
            for future in as_completed(futures):
                try:
                    future_result = future.result()
                    if future_result:
                        if future_result.get("error", None):
                            result.append(
                                {
                                    "file_id": future_result["file_id"],
                                    "status": StatusType.FAILED.value,
                                    "error": future_result["error"],
                                }
                            )
                        else:
                            result.append(
                                {
                                    "file_id": future_result["file_id"],
                                    "status": StatusType.COMPLETED.value,
                                }
                            )
                except Exception as e:
                    logger.error(f"Error in future result: {str(e)}")
                    file_id = None
                    for i, f in enumerate(futures):
                        if f == future:
                            file_id = (
                                deleted_files[i] if i < len(deleted_files) else None
                            )
                            break

                    result.append(
                        {
                            "file_id": file_id,
                            "status": StatusType.FAILED.value,
                            "error": str(e),
                        }
                    )

            all_successful = all(
                item.get("status") == StatusType.COMPLETED.value for item in result
            )
            any_failed = any(
                item.get("status") == StatusType.FAILED.value for item in result
            )

            if all_successful:
                kb_file.status = StatusType.COMPLETED.value
            elif any_failed and len(result) > 0:
                kb_file.status = StatusType.PARTIAL_COMPLETED.value
            elif len(result) == 0:
                kb_file.status = StatusType.FAILED.value

            if result:
                errors = [item.get("error") for item in result if item.get("error")]
                kb_file.last_error = errors[-1] if errors else kb_file.last_error

            kb_file.save()

        return result

    except Exception as e:
        logger.exception(f"Error in remove_from_kb: {str(e)}")

        try:
            kb_file = KnowledgeBaseFile.all_objects.get(id=kb_file_id)
            kb_file.status = StatusType.FAILED.value
            kb_file.last_error = str(e)
            kb_file.save()
        except Exception as inner_e:
            logger.error(f"Error updating KB status: {inner_e}")

        raise e


@temporal_activity(time_limit=3600, queue="tasks_l")
def ingest_files_to_s3(files, kb_id, org):
    if not files:
        return None

    # Check if KB was deleted or cancelled before starting
    if is_kb_deleted_or_cancelled(kb_id):
        logger.info(f"KB {kb_id} was deleted/cancelled, skipping file ingestion")
        return None

    try:
        ingest_futures = []
        docs = []
        file_errors = {}
        latest_error = None
        kb_file = KnowledgeBaseFile.objects.get(id=kb_id)
        kb_file.status = StatusType.PROCESSING.value
        kb_file.save()

        with ThreadPoolExecutor(max_workers=5) as executor:
            for file_data, file_path in files.items():
                # Check if KB was deleted or cancelled before submitting each file
                if is_kb_deleted_or_cancelled(kb_id):
                    logger.info(
                        f"KB {kb_id} was deleted/cancelled during ingestion, stopping"
                    )
                    executor.shutdown(wait=False, cancel_futures=True)
                    return None

                indexer = KBIndexer()
                # Wrap function with OTel context propagation for thread safety
                wrapped_process_s3_file = wrap_for_thread(indexer.process_s3_file)
                ingest_futures.append(
                    executor.submit(
                        wrapped_process_s3_file, file_path, file_data, kb_id, org
                    )
                )

            for future in as_completed(ingest_futures):
                # Check if KB was deleted or cancelled while processing
                if is_kb_deleted_or_cancelled(kb_id):
                    logger.info(
                        f"KB {kb_id} was deleted/cancelled during ingestion, stopping"
                    )
                    executor.shutdown(wait=False, cancel_futures=True)
                    return None

                try:
                    result = future.result()
                    if result and "file_id" in result:
                        if result.get("error"):
                            file_errors[str(result["file_id"])] = result["error"]
                            latest_error = result["error"]
                        else:
                            docs.append(result["file_id"])
                except Exception as e:
                    logger.error(f"Error processing file: {str(e)}")
                    latest_error = str(e)

        # Final check before updating status
        if is_kb_deleted_or_cancelled(kb_id):
            logger.info(f"KB {kb_id} was deleted/cancelled, skipping status update")
            return None

        if docs:
            Files.objects.filter(id__in=docs).update(status=StatusType.COMPLETED.value)
        # Keep each file's own error so the files table can show why it failed.
        for failed_file in Files.objects.filter(id__in=list(file_errors)):
            Files.objects.filter(id=failed_file.id).update(
                status=StatusType.FAILED.value,
                metadata=_file_metadata_with_error(
                    failed_file.metadata, file_errors[str(failed_file.id)]
                ),
            )

        kb_file.refresh_from_db()
        file_statuses = list(kb_file.files.values_list("status", flat=True))
        kb_file.last_error = latest_error[:10000] if latest_error else None

        if any(status == StatusType.PROCESSING.value for status in file_statuses):
            kb_file.status = StatusType.PROCESSING.value
        elif all(status == StatusType.FAILED.value for status in file_statuses):
            kb_file.status = StatusType.FAILED.value
        elif any(status == StatusType.FAILED.value for status in file_statuses):
            kb_file.status = StatusType.PARTIAL_COMPLETED.value
        elif all(status == StatusType.COMPLETED.value for status in file_statuses):
            kb_file.status = StatusType.COMPLETED.value
        else:
            kb_file.status = StatusType.COMPLETED.value

        kb_file.save()

        return docs

    except Exception as e:
        logger.exception(f"Error processing files: {e}")

        try:
            kb_file = KnowledgeBaseFile.objects.get(id=kb_id)
            kb_file.status = StatusType.FAILED.value
            kb_file.last_error = str(e)
            kb_file.save()
        except Exception as inner_e:
            logger.error(f"Error updating KB status: {inner_e}")

        return None


@temporal_activity(time_limit=3600, queue="tasks_l")
def remove_kb_files(files, org, kb_id):
    if not kb_id:
        return None
    try:
        result = None
        kb_files_to_update = []

        if files:
            try:
                deleted_files = Files.objects.filter(id__in=files)
                kb_file = KnowledgeBaseFile.all_objects.get(
                    id=kb_id, organization_id=org
                )
                kb_file.status = StatusType.PROCESSING.value
                kb_file.save()
                kb_files_to_update.append(kb_file)

                result = remove_from_kb(
                    deleted_files.values_list("id", flat=True), str(kb_id), org
                )
            except Exception as e:
                logger.error(f"Error removing files from KB {kb_id}: {str(e)}")
                for kb_file in kb_files_to_update:
                    kb_file.status = StatusType.FAILED.value
                    kb_file.last_error = str(e)
                    kb_file.save()

                Files.objects.filter(id__in=files).update(
                    status=StatusType.FAILED.value
                )
                raise e
        else:
            kbs = KnowledgeBaseFile.all_objects.filter(
                id__in=kb_id, organization_id=org
            ).prefetch_related("files")

            for kb_file in kbs:
                try:
                    deleted_files = kb_file.files.filter(deleted=False)
                    deleted_files.update(status=StatusType.DELETING.value)

                    kb_file.status = StatusType.PROCESSING.value
                    kb_file.save()
                    kb_files_to_update.append(kb_file)

                    result = remove_from_kb(
                        deleted_files.values_list("id", flat=True), str(kb_file.id), org
                    )
                except Exception as e:
                    logger.error(f"Error removing files from KB {kb_file.id}: {str(e)}")
                    kb_file.status = StatusType.FAILED.value
                    kb_file.last_error = str(e)
                    kb_file.save()

                    deleted_files.update(status=StatusType.FAILED.value)
                    continue

        if result:
            for res in result:
                try:
                    file_instance = Files.objects.filter(id=res["file_id"]).first()
                    if file_instance:
                        if res.get("error", None):
                            file_instance.metadata = _file_metadata_with_error(
                                file_instance.metadata, res["error"]
                            )
                        file_instance.status = res["status"]
                        file_instance.deleted = (
                            True
                            if res["status"] == StatusType.COMPLETED.value
                            else False
                        )
                        file_instance.save()
                except Exception as e:
                    logger.error(
                        f"Error updating file status for file {res.get('file_id')}: {str(e)}"
                    )

        return result

    except Exception as e:
        logger.exception(f"Error deleting file from Knowledge Base: {e}")

        if kb_id and isinstance(kb_id, str):
            try:
                kb_file = KnowledgeBaseFile.all_objects.get(
                    id=kb_id, organization_id=org
                )
                kb_file.status = StatusType.FAILED.value
                kb_file.last_error = str(e)
                kb_file.save()
            except Exception:
                pass

        return None


# The remote sweep stops starting deletions two minutes before the time limit.
_REMOTE_SWEEP_BUDGET_SECONDS = 8 * 60


@temporal_activity(time_limit=10 * 60, queue="default")
def delete_unused_compare_folder():
    deadline = time.monotonic() + _REMOTE_SWEEP_BUDGET_SECONDS
    # Markers are visible here only when this worker shares the API's root
    # (standalone, or a shared volume); API processes sweep their own roots.
    sweep_local_compare_root()
    # Pages are reachable from any process, including those whose marker
    # lives in another container or was lost with it.
    sweep_remote_compare_prefixes(deadline=deadline)

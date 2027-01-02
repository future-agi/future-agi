import asyncio
import json
import random
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from uuid import UUID

import numpy as np
import structlog
from django.db import transaction

from accounts.models.organization import Organization
from agentic_eval.core_evals.fi_utils.token_count_helper import (
    cost_is_unknown,
    usage_cost,
)
from evaluations.usage_step import (
    activity_event_id,
    scheduled_activity,
    usage_event_id_kwargs,
)
from model_hub.services.dataset_job_writes import save_from_job
from model_hub.utils.compare_cleanup import (
    sweep_local_compare_root,
    sweep_remote_compare_prefixes,
)

# Activity-aware stub: invocations raise a Temporal non-retryable
# ApplicationError (these tasks run inside Temporal evaluation activities).
from tfc.ee_stub import _ee_activity_stub as _ee_stub
from tfc.temporal.drop_in.marks_failed import MarksFailedTaskWorkflow, failure_marker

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
from tfc.utils.evaluation_denials import UsageRefused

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
from model_hub.utils.kb_helpers import (  # noqa: E402
    is_kb_deleted_or_cancelled,
    update_kb_status_from_files,
)
from model_hub.utils.kb_indexer import KB_TABLE_NAME, KBIndexer
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.temporal import temporal_activity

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


# The generator asks a model about a tenth of the example rows, all at once.
MAX_EXAMPLE_ROWS = 200


@temporal_activity(
    time_limit=3600,
    queue="tasks_xl",
    workflow_class=MarksFailedTaskWorkflow,
)
def generate_new_rows(
    dataset_id, validated_data, gen_columns, new_rows_id, sample_size_reference_data=5
):
    try:
        _write_generated_rows(dataset_id, validated_data, gen_columns, new_rows_id)
    except Exception as exc:
        from model_hub.tasks.annotation_export import _temporal_will_retry

        # A retry fills the same rows, so only the last try shows a failure.
        if getattr(exc, "non_retryable", False) or not _temporal_will_retry():
            _mark_new_rows_failed(dataset_id, gen_columns, new_rows_id, exc)
        raise


@failure_marker("generate_new_rows")
def mark_generate_new_rows_failed(
    dataset_id,
    validated_data=None,
    gen_columns=None,
    new_rows_id=None,
    sample_size_reference_data=5,
) -> None:
    """Settle still-RUNNING new rows/columns if generate_new_rows dies."""
    if not new_rows_id:
        return
    _mark_new_rows_failed(
        dataset_id,
        gen_columns or [],
        new_rows_id,
        RuntimeError("Synthetic row generation failed before completion."),
    )


def _mark_new_rows_failed(dataset_id, gen_columns, new_rows_id, error) -> None:
    """Show the failure in the new rows only; the other rows keep their values."""
    try:
        Cell.no_workspace_objects.filter(
            dataset_id=dataset_id,
            row_id__in=new_rows_id,
            status=CellStatus.RUNNING.value,
            deleted=False,
        ).update(
            status=CellStatus.ERROR.value,
            value_infos={"reason": synthetic_failure_reason(error)},
        )
        Column.no_workspace_objects.filter(
            dataset_id=dataset_id,
            name__in=[col["name"] for col in gen_columns],
            status=StatusType.RUNNING.value,
            deleted=False,
        ).update(status=StatusType.COMPLETED.value)
    except Exception:
        logger.exception("synthetic_new_rows_mark_failed", dataset_id=str(dataset_id))


def _stored_values(dataset, columns, row_ids) -> dict:
    """The rows as the generator reads them, in the order of ``row_ids``.

    Every column has one value per row, also where a row has no cell yet: the
    generator can't read columns of different lengths.
    """
    stored = {
        (row_id, column_id): value
        for row_id, column_id, value in Cell.objects.filter(
            dataset=dataset, row_id__in=row_ids, column__in=columns
        ).values_list("row_id", "column_id", "value")
    }
    return {
        column.name: [stored.get((row_id, column.pk)) for row_id in row_ids]
        for column in columns
    }


def _write_generated_rows(dataset_id, validated_data, gen_columns, new_rows_id):
    dataset = Dataset.objects.get(id=dataset_id)
    agent = SyntheticDataAgent(
        dataset_id=dataset_id,
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
    )
    total_columns = Column.objects.filter(dataset=dataset, deleted=False).exclude(
        source__in=[
            SourceChoices.EXPERIMENT.value,
            SourceChoices.EXPERIMENT_EVALUATION.value,
            SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
        ]
    )
    fill_columns = list(total_columns)
    if validated_data.get("append_only"):
        # The other columns belong to their own jobs: their state is not ours.
        generated = {col["name"] for col in gen_columns}
        fill_columns = [col for col in fill_columns if col.name in generated]
    all_rows = Row.objects.filter(dataset=dataset, deleted=False).exclude(
        id__in=new_rows_id
    )
    sampled_row_ids = list(all_rows.values_list("id", flat=True))
    if len(sampled_row_ids) > MAX_EXAMPLE_ROWS:
        sampled_row_ids = random.sample(sampled_row_ids, MAX_EXAMPLE_ROWS)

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
                    # The rules set per column in the form, as on creation.
                    **({"property": col["property"]} if col.get("property") else {}),
                }
                for col in gen_columns
            ],
            "schema": {col["name"]: {"type": col["data_type"]} for col in gen_columns},
            "batch_size": validated_data["num_rows"],
            **_knowledge_base_payload(
                _dataset_knowledge_base_id(
                    validated_data.get("kb_id"), dataset_id, dataset.organization_id
                ),
                validated_data["dataset"]["description"],
                dataset.organization_id,
            ),
        }
        # The generator plans from documents or from example rows, never from
        # both, and it can't plan from examples that hold no value.
        if "knowledge_base" not in payload:
            examples = _stored_values(dataset, total_columns, sampled_row_ids)
            if any(value for values in examples.values() for value in values):
                payload["reference_data"] = examples

        started_at = time.monotonic()
        synthetic_df = agent.generate_and_validate(payload)
        logger.info(
            "synthetic_row_generation_completed",
            dataset_id=str(dataset_id),
            num_rows=validated_data["num_rows"],
            gen_columns_count=len(gen_columns),
            reference_rows_count=len(sampled_row_ids),
            duration_ms=round((time.monotonic() - started_at) * 1000, 2),
        )

        for col in fill_columns:
            for i in range(validated_data["num_rows"]):
                try:
                    value = synthetic_df.iloc[i][col.name]
                except (KeyError, IndexError):
                    value = ""
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)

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

            # Status only: the column may have been renamed while this ran.
            Column.objects.filter(pk=col.pk).update(status=StatusType.COMPLETED.value)

    else:
        logger.info("ADDING EMPTY VALUES FOR NEW ROWS")
        for col in fill_columns:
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


def _mark_new_columns_failed(
    dataset_id, row_ids, new_column_db_model_ids, error
) -> None:
    """Settle still-RUNNING cells/columns for a failed generate_new_columns job."""
    if not new_column_db_model_ids:
        return
    try:
        cell_qs = Cell.no_workspace_objects.filter(
            dataset_id=dataset_id,
            column_id__in=list(new_column_db_model_ids),
            status=CellStatus.RUNNING.value,
            deleted=False,
        )
        if row_ids:
            cell_qs = cell_qs.filter(row_id__in=list(row_ids))
        cell_qs.update(
            status=CellStatus.ERROR.value,
            value_infos={"reason": synthetic_failure_reason(error)},
        )
        for col_id in new_column_db_model_ids:
            has_pass = Cell.no_workspace_objects.filter(
                dataset_id=dataset_id,
                column_id=col_id,
                status=CellStatus.PASS.value,
                deleted=False,
                row__deleted=False,
            ).exists()
            Column.no_workspace_objects.filter(
                id=col_id,
                dataset_id=dataset_id,
                status=StatusType.RUNNING.value,
                deleted=False,
            ).update(
                status=(
                    StatusType.PARTIAL_COMPLETED.value
                    if has_pass
                    else StatusType.FAILED.value
                )
            )
    except Exception:
        logger.exception(
            "synthetic_new_columns_mark_failed", dataset_id=str(dataset_id)
        )


@temporal_activity(
    time_limit=3600,
    queue="tasks_xl",
    workflow_class=MarksFailedTaskWorkflow,
)
def generate_new_columns(
    dataset_id,
    row_ids,
    validated_data,
    new_columns_required_info,
    new_column_db_model_ids,
    gen_columns,
    max_order,
):
    try:
        dataset = Dataset.objects.get(id=dataset_id)
        agent = SyntheticDataAgent(
            dataset_id=dataset_id,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
        )
        # Read once: the generated values are matched to the rows by position.
        rows = list(Row.objects.filter(id__in=row_ids))
        new_column_db_models = list(
            Column.objects.filter(id__in=new_column_db_model_ids)
        )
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
                    **(
                        {"values": col["values"]}
                        if col.get("values") is not None
                        else {}
                    ),
                }
                for col in new_columns_required_info
            ],
            "schema": {
                col["name"]: {"type": col["data_type"]}
                for col in new_columns_required_info
            },
            "reference_data": _stored_values(
                dataset,
                [col for col in total_columns if col not in new_column_db_models],
                [row.pk for row in rows],
            ),
            "batch_size": max_order,
        }

        synthetic_columns = asyncio.run(agent.generate_column_data(payload))

        for row_index, row in enumerate(rows):
            for col in new_column_db_models:
                try:
                    value = synthetic_columns.iloc[row_index][col.name]
                    # weird bug with model generating arrays for booleans, temp fix
                    if isinstance(value, np.generic):
                        value = value.item()
                except (KeyError, IndexError):
                    value = ""

                cell, _ = Cell.objects.get_or_create(
                    dataset=dataset, column=col, row=row
                )
                cell.value = value
                cell.status = CellStatus.PASS.value
                cell.save()

        # Mark newly populated columns COMPLETED so they never remain stuck in RUNNING.
        Column.no_workspace_objects.filter(
            id__in=[col.id for col in new_column_db_models],
            dataset=dataset,
            status=StatusType.RUNNING.value,
            deleted=False,
        ).update(status=StatusType.COMPLETED.value)
    except Exception as exc:
        from model_hub.tasks.annotation_export import _temporal_will_retry

        if getattr(exc, "non_retryable", False) or not _temporal_will_retry():
            _mark_new_columns_failed(dataset_id, row_ids, new_column_db_model_ids, exc)
        raise


@failure_marker("generate_new_columns")
def mark_generate_new_columns_failed(
    dataset_id,
    row_ids=None,
    validated_data=None,
    new_columns_required_info=None,
    new_column_db_model_ids=None,
    gen_columns=None,
    max_order=None,
) -> None:
    """Settle still-RUNNING columns/cells if generate_new_columns dies."""
    _mark_new_columns_failed(
        dataset_id,
        row_ids,
        new_column_db_model_ids,
        RuntimeError("Synthetic column generation failed before completion."),
    )


def _knowledge_base_payload(kb_id, description, organization_id) -> dict:
    """The generator's knowledge base input, or ``{}`` without matching documents."""
    if not kb_id:
        return {}
    doc_ids = KBIndexer().get_subset_kb_id(
        description, kb_id, organization_id=str(organization_id)
    )
    if not doc_ids:
        return {}
    return {
        "knowledge_base": {
            "table_name": KB_TABLE_NAME,
            "kb_id": kb_id,
            "doc_ids": [str(doc_id) for doc_id in doc_ids],
        }
    }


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
        knowledge_base_has_indexed_content,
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
    if not knowledge_base_has_indexed_content(kb):
        raise KnowledgeBaseUnavailable()
    return str(kb.pk)


class SyntheticDataUsageLimitExceeded(UsageRefused):
    """The organization has no synthetic-data usage left."""


SYNTHETIC_USAGE_LIMIT_MESSAGE = (
    "Usage limit reached for synthetic data generation. "
    "Upgrade your plan or try again later."
)
SYNTHETIC_GENERIC_FAILURE_MESSAGE = (
    "Synthetic data generation failed. Please try again or contact support."
)


def synthetic_failure_reason(error: Exception) -> str:
    """Fixed, user-facing text for a failed synthetic dataset run.

    Raw exception text can carry provider, agent or database internals, so
    only known user-actionable failures get a specific message.
    """
    if isinstance(error, SyntheticDataUsageLimitExceeded):
        return SYNTHETIC_USAGE_LIMIT_MESSAGE
    return SYNTHETIC_GENERIC_FAILURE_MESSAGE


def _is_superseded_synthetic_request(
    dataset_id: UUID | str, request_uuid: str | None
) -> bool:
    """Return True when a newer request has replaced ``request_uuid``."""
    if not request_uuid:
        return False
    task_manager = SyntheticTaskManager()
    if task_manager.is_cancelled(str(dataset_id), request_uuid):
        return True
    task_info = task_manager.get_task_info(str(dataset_id))
    latest_uuid = task_info.get("request_uuid") if isinstance(task_info, dict) else None
    return bool(latest_uuid and latest_uuid != request_uuid)


def clear_synthetic_generation_error(
    dataset_id: UUID | str, request_uuid: str | None = None
) -> None:
    """Clear stale synthetic generation failure state while ``request_uuid`` is current."""
    with transaction.atomic():
        dataset = (
            Dataset.no_workspace_objects.select_for_update(of=("self",))
            .filter(id=dataset_id)
            .first()
        )
        if dataset is None or _is_superseded_synthetic_request(
            dataset_id, request_uuid
        ):
            return
        cfg = (
            dict(dataset.dataset_config)
            if isinstance(dataset.dataset_config, dict)
            else {}
        )
        changed = False
        for key in ("synthetic_generation_error", "synthetic_generation_status"):
            if key in cfg:
                del cfg[key]
                changed = True
        if changed:
            dataset.dataset_config = cfg
            dataset.save(update_fields=["dataset_config", "updated_at"])


@temporal_activity(
    time_limit=3600 * 12,
    queue="tasks_xl",
    workflow_class=MarksFailedTaskWorkflow,
)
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

        clear_synthetic_generation_error(dataset_id, request_uuid)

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
                raise SyntheticDataUsageLimitExceeded.from_check(_usage_check)

        dataset = Dataset.objects.get(id=dataset_id)
        agent = SyntheticDataAgent(
            dataset_id=dataset_id,
            request_uuid=request_uuid,
            organization_id=organization.id,
            workspace_id=dataset.workspace_id,
        )
        save_from_job(dataset_id, status=StatusType.RUNNING.value, failure_reason=None)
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
        payload.update(
            _knowledge_base_payload(
                kb_id, validated_data["dataset"]["description"], organization.id
            )
        )

        logger.info(f"payload: {payload}")

        synthetic_df = agent.generate_and_validate(payload)
        if not agent.should_continue():
            # If this run was stopped without a newer replacement taking over,
            # do not leave RUNNING columns and cells stranded indefinitely.
            if not _is_superseded_synthetic_request(dataset_id, request_uuid):
                mark_synthetic_dataset_failed(
                    dataset_id,
                    "Synthetic data generation was cancelled before completion.",
                )
            return
        tik_total_tokens = 0
        for col in synthetic_df.columns:
            for value in synthetic_df[col]:
                tik_total_tokens += (
                    count_text_tokens(str(value)) if count_text_tokens else 0
                )

        rows = list(
            Row.objects.filter(dataset=dataset, deleted=False).order_by("order")
        )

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
                    deleted=False,
                )

                for df_index in range(min(synthetic_df.shape[0], len(rows))):
                    try:
                        value = synthetic_df.iloc[df_index][column_name]

                        cell = Cell.objects.get(
                            dataset=dataset,
                            column=column,
                            row=rows[df_index],
                            deleted=False,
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

        # Settle any remaining RUNNING cells (e.g. LLM returned fewer rows than
        # created in DB or omitted a requested column) before marking Completed.
        Cell.no_workspace_objects.filter(
            dataset=dataset,
            status=CellStatus.RUNNING.value,
            deleted=False,
        ).update(
            status=CellStatus.ERROR.value,
            value_infos={
                "reason": "Synthetic generation did not produce a value for this cell."
            },
        )
        remaining_running_cols = list(
            Column.no_workspace_objects.filter(
                dataset=dataset,
                status=StatusType.RUNNING.value,
                deleted=False,
            )
        )
        for col in remaining_running_cols:
            has_pass = Cell.no_workspace_objects.filter(
                dataset=dataset,
                column=col,
                status=CellStatus.PASS.value,
                deleted=False,
                row__deleted=False,
            ).exists()
            Column.no_workspace_objects.filter(
                id=col.id, status=StatusType.RUNNING.value, deleted=False
            ).update(
                status=(
                    StatusType.PARTIAL_COMPLETED.value
                    if has_pass
                    else StatusType.FAILED.value
                )
            )
        agent.update_current_creation(100.0)

        recommendations = EvalRecommender(dataset_id=dataset_id).recommend_evals()
        recommend_evals = recommendations.get("recommended_evals", [])
        (
            recommend_evals.append("Deterministic Evals")
            if "Deterministic Evals" not in recommend_evals
            else recommend_evals
        )
        save_from_job(
            dataset_id,
            {
                "eval_recommendations": recommend_evals,
                "synthetic_generation_status": "completed",
                "synthetic_generation_error": None,
            },
            status=StatusType.COMPLETED.value,
        )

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
                    raise ValueError(
                        "API call not allowed : Error validating the api call."
                    )

                if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
                    raise ValueError("API call not allowed : ", api_call_log_row.status)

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

                cost = getattr(agent, "cost", None)
                if (
                    not (cost or {}).get("total_cost")
                    and not cost_is_unknown(cost)
                    and hasattr(agent, "llm")
                ):
                    cost = getattr(agent.llm, "cost", None)
                actual_cost, cost_flag = usage_cost(cost, source="synthetic_dataset")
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
                                "workspace_id": str(
                                    getattr(dataset, "workspace_id", None) or ""
                                ),
                                "raw_cost_usd": str(actual_cost),
                                **cost_flag,
                                **llm_usage_properties(agent),
                            },
                            **usage_event_id_kwargs(
                                activity_event_id(
                                    scheduled_activity(),
                                    "synthetic_dataset",
                                    dataset.id,
                                )
                            ),
                        )
                    )
            except Exception:
                pass  # Metering failure must not break the action

    except Exception as e:
        logger.exception(f"Error in create_synthetic_dataset: {str(e)}")
        user_error = str(e).strip() or "Synthetic dataset generation failed."
        from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable

        # A refused knowledge base fails before any task state exists, so
        # there is no task to mark failed.
        if not isinstance(e, KnowledgeBaseUnavailable):
            try:
                task_manager = SyntheticTaskManager()
                task_manager.mark_failed(
                    str(dataset_id), error=user_error, request_uuid=request_uuid
                )
            except (OSError, RuntimeError, TypeError, ValueError) as task_err:
                logger.error(
                    "synthetic_task_mark_failed_error",
                    dataset_id=str(dataset_id),
                    error=str(task_err),
                )
        try:
            with transaction.atomic():
                failed_dataset = (
                    Dataset.no_workspace_objects.select_for_update(of=("self",))
                    .filter(id=dataset_id)
                    .first()
                )
                is_superseded = not isinstance(
                    e, KnowledgeBaseUnavailable
                ) and _is_superseded_synthetic_request(dataset_id, request_uuid)
                if failed_dataset is not None and not is_superseded:
                    failed_dataset.status = StatusType.FAILED.value
                    cfg = (
                        dict(failed_dataset.dataset_config)
                        if isinstance(failed_dataset.dataset_config, dict)
                        else {}
                    )
                    cfg["synthetic_generation_status"] = "failed"
                    cfg["synthetic_generation_error"] = user_error[:1000]
                    failed_dataset.dataset_config = cfg
                    # Fixed user-facing text: raw exception text can carry provider,
                    # agent or database internals.
                    failed_dataset.failure_reason = synthetic_failure_reason(e)
                    failed_dataset.save()
                    Column.no_workspace_objects.filter(
                        dataset=failed_dataset,
                        status=StatusType.RUNNING.value,
                        deleted=False,
                    ).update(status=StatusType.FAILED.value)
                    Cell.no_workspace_objects.filter(
                        dataset=failed_dataset,
                        status=CellStatus.RUNNING.value,
                        deleted=False,
                    ).update(
                        status=CellStatus.ERROR.value,
                        value_infos={"reason": user_error[:1000]},
                    )
        except Exception:
            logger.exception(
                "synthetic_dataset_status_update_failed", dataset_id=str(dataset_id)
            )
        raise e


def mark_synthetic_dataset_failed(dataset_id, error_message: str) -> None:
    """Mark running synthetic columns/cells as failed and record the error on dataset_config."""
    reason = (
        str(error_message or "Synthetic dataset generation failed.").strip()
        or "Synthetic dataset generation failed."
    )
    try:
        Column.no_workspace_objects.filter(
            dataset_id=dataset_id,
            status=StatusType.RUNNING.value,
            deleted=False,
        ).update(status=StatusType.FAILED.value)
        Cell.no_workspace_objects.filter(
            dataset_id=dataset_id,
            status=CellStatus.RUNNING.value,
            deleted=False,
        ).update(
            status=CellStatus.ERROR.value,
            value_infos={"reason": reason},
        )
        dataset = Dataset.no_workspace_objects.filter(id=dataset_id).first()
        if dataset is not None:
            config = (
                dict(dataset.dataset_config)
                if isinstance(dataset.dataset_config, dict)
                else {}
            )
            config["synthetic_generation_status"] = "failed"
            config["synthetic_generation_error"] = reason[:1000]
            dataset.dataset_config = config
            dataset.status = StatusType.FAILED.value
            dataset.failure_reason = reason[:1000]
            dataset.save(
                update_fields=[
                    "dataset_config",
                    "status",
                    "failure_reason",
                    "updated_at",
                ]
            )
    except Exception:
        logger.exception(
            "synthetic_dataset_failure_state_update_failed",
            dataset_id=str(dataset_id),
        )


@failure_marker("create_synthetic_dataset")
def mark_create_synthetic_dataset_job_failed(
    validated_data=None,
    dataset_id=None,
    organization_id=None,
    creating_synthetic_dataset=None,
    request_uuid=None,
) -> None:
    """Settle still-RUNNING synthetic dataset if the Temporal activity dies."""
    if dataset_id is None:
        return
    if _is_superseded_synthetic_request(dataset_id, request_uuid):
        return
    dataset = Dataset.no_workspace_objects.filter(id=dataset_id, deleted=False).first()
    if dataset is None or dataset.status != StatusType.RUNNING.value:
        return
    mark_synthetic_dataset_failed(dataset_id, SYNTHETIC_GENERIC_FAILURE_MESSAGE)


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

            kb_file.save(update_fields=["status", "last_error", "updated_at"])

        return result

    except Exception as e:
        logger.exception(f"Error in remove_from_kb: {str(e)}")

        try:
            kb_file = KnowledgeBaseFile.all_objects.get(id=kb_file_id)
            kb_file.status = StatusType.FAILED.value
            kb_file.last_error = str(e)
            kb_file.save(update_fields=["status", "last_error", "updated_at"])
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
        if kb_file.status == StatusType.DELETING.value:
            logger.info("kb_deleted_or_cancelled_skip_ingestion", kb_id=kb_id)
            return None
        kb_file.status = StatusType.PROCESSING.value
        kb_file.save(update_fields=["status", "updated_at"])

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

        update_kb_status_from_files(
            kb_id,
            completed_file_ids=docs,
            failed_file_errors=file_errors,
            last_error=latest_error,
            metadata_updater=_file_metadata_with_error,
        )

        return docs

    except Exception as e:
        logger.exception(f"Error processing files: {e}")

        try:
            kb_file = KnowledgeBaseFile.objects.get(id=kb_id)
            kb_file.status = StatusType.FAILED.value
            kb_file.last_error = str(e)
            kb_file.save(update_fields=["status", "last_error", "updated_at"])
        except Exception as inner_e:
            logger.error(f"Error updating KB status: {inner_e}")

        return None


# Rows whose cell text is loaded at once when indexing a dataset into a KB.
DATASET_KB_ROW_BATCH = 500


@temporal_activity(time_limit=3600, queue="tasks_l")
def ingest_dataset_rows_to_kb(dataset_id, column_ids, kb_id, org):
    """Index an existing dataset's rows into a Knowledge Base.

    For each row, the values of `column_ids` are concatenated (in the given
    order) into one document and embedded via KBIndexer.process_content,
    reusing the same chunk/embed/upsert path as file-based ingestion.
    """
    if not column_ids:
        return None

    if is_kb_deleted_or_cancelled(kb_id):
        logger.info("kb_dataset_ingest_skipped_kb_deleted", kb_id=str(kb_id))
        return None

    try:
        kb_file = KnowledgeBaseFile.objects.get(id=kb_id)
        kb_file.status = StatusType.PROCESSING.value
        kb_file.save(update_fields=["status", "updated_at"])

        row_ids = list(
            Row.objects.filter(dataset_id=dataset_id, deleted=False)
            .order_by("order", "id")
            .values_list("id", flat=True)
        )

        indexer = KBIndexer()
        # A Temporal retry starts again from the first row, so drop what earlier
        # attempts stored for this dataset. Files can be added to the knowledge
        # base while this runs; their chunks are left alone.
        try:
            indexer.remove_dataset_chunks_from_kb(str(dataset_id), str(kb_id), str(org))
        except Exception:
            # Vector-store boundary: a failed clear must not fail the ingest. A
            # chunk stored again still replaces its earlier copy; only chunks of
            # rows edited or removed since the earlier attempt can stay.
            logger.exception("kb_dataset_ingest_clear_failed", kb_id=str(kb_id))
        indexed_count = 0
        error_count = 0
        latest_error = None

        # One worker pool shared across every row, instead of process_content
        # spinning up its own each call.
        with ThreadPoolExecutor(max_workers=20) as shared_executor:
            for start in range(0, len(row_ids), DATASET_KB_ROW_BATCH):
                # Only one batch of cell text is held in memory at a time.
                batch = row_ids[start : start + DATASET_KB_ROW_BATCH]
                cells_by_row: dict[Any, dict[str, Any]] = {}
                for row_id, column_id, value in (
                    Cell.objects.filter(
                        row_id__in=batch, column_id__in=column_ids, deleted=False
                    )
                    .exclude(value__isnull=True)
                    .exclude(value="")
                    .values_list("row_id", "column_id", "value")
                ):
                    cells_by_row.setdefault(row_id, {})[str(column_id)] = value

                for row_id in batch:
                    if is_kb_deleted_or_cancelled(kb_id):
                        logger.info(
                            "kb_dataset_ingest_stopped_kb_deleted", kb_id=str(kb_id)
                        )
                        return None

                    row_cells = cells_by_row.get(row_id, {})
                    row_text = "\n\n".join(
                        row_cells[col_id]
                        for col_id in column_ids
                        if col_id in row_cells
                    )
                    if not row_text.strip():
                        continue

                    try:
                        indexer.process_content(
                            row_text,
                            str(row_id),
                            str(kb_id),
                            str(org),
                            executor=shared_executor,
                            source_dataset_id=str(dataset_id),
                        )
                        indexed_count += 1
                    except Exception as e:
                        # Embedding/vector-store boundary: one row's failure is
                        # recorded on the KB and ingestion continues.
                        logger.exception(
                            "kb_dataset_row_index_failed",
                            row_id=str(row_id),
                            kb_id=str(kb_id),
                        )
                        error_count += 1
                        latest_error = str(e)

                # The indexer keeps every chunk it embeds; these are stored now.
                indexer.chunks.clear()

        if is_kb_deleted_or_cancelled(kb_id):
            logger.info(
                "kb_dataset_ingest_status_update_skipped_kb_deleted", kb_id=str(kb_id)
            )
            return None

        kb_file.refresh_from_db()
        if error_count:
            kb_file.status = (
                StatusType.PARTIAL_COMPLETED.value
                if indexed_count
                else StatusType.FAILED.value
            )
            kb_file.last_error = (
                f"{error_count} row(s) failed to index. {latest_error}"[:10000]
            )
        elif not indexed_count:
            kb_file.status = StatusType.FAILED.value
            kb_file.last_error = "No content found in the selected columns to index."
        else:
            kb_file.status = StatusType.COMPLETED.value
        kb_file.save(update_fields=["status", "last_error", "updated_at"])

        return {"indexed": indexed_count, "errors": error_count}

    except Exception as e:
        logger.exception(
            "kb_dataset_ingest_failed", dataset_id=str(dataset_id), kb_id=str(kb_id)
        )
        try:
            kb_file = KnowledgeBaseFile.objects.get(id=kb_id)
            kb_file.status = StatusType.FAILED.value
            kb_file.last_error = str(e)
            kb_file.save(update_fields=["status", "last_error", "updated_at"])
        except Exception:
            # Activity boundary: the failure is already logged above; a status
            # write that also fails is logged and the activity still returns.
            logger.exception("kb_dataset_ingest_status_update_failed", kb_id=str(kb_id))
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
                kb_file.save(update_fields=["status", "updated_at"])
                kb_files_to_update.append(kb_file)

                result = remove_from_kb(
                    deleted_files.values_list("id", flat=True), str(kb_id), org
                )
            except Exception as e:
                logger.error(f"Error removing files from KB {kb_id}: {str(e)}")
                for kb_file in kb_files_to_update:
                    kb_file.status = StatusType.FAILED.value
                    kb_file.last_error = str(e)
                    kb_file.save(update_fields=["status", "last_error", "updated_at"])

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
                    kb_file.save(update_fields=["status", "updated_at"])
                    kb_files_to_update.append(kb_file)

                    result = remove_from_kb(
                        deleted_files.values_list("id", flat=True), str(kb_file.id), org
                    )
                    # The whole KB is going away: also drop chunks that no
                    # Files row points at (KBs built from dataset rows store
                    # chunks under row ids and have no files at all).
                    KBIndexer().remove_all_chunks_from_kb(str(kb_file.id), str(org))
                except Exception as e:
                    logger.error(f"Error removing files from KB {kb_file.id}: {str(e)}")
                    kb_file.status = StatusType.FAILED.value
                    kb_file.last_error = str(e)
                    kb_file.save(update_fields=["status", "last_error", "updated_at"])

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
                kb_file.save(update_fields=["status", "last_error", "updated_at"])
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

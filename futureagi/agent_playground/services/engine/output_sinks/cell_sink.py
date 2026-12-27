"""
Cell Output Sink — writes node outputs to model_hub.Cell model.

Required sink config keys:
    - dataset_id: str (UUID)
    - column_id: str (UUID)
    - row_id: str (UUID)

Optional sink config keys:
    - output_key: str — which output port value to store (defaults to first output key)

Required context:
    - OutputSinkContext.graph_execution_id: the run's GraphExecution. The dataset,
      column and row must belong to that run's organization; otherwise store()
      raises ValueError. Callers without it (e.g. execute_node_standalone_activity)
      are rejected.
"""

import json
from typing import Any
from uuid import UUID

import structlog

from agent_playground.services.engine.output_sink import (
    BaseOutputSink,
    OutputSinkContext,
    register_sink,
)

logger = structlog.get_logger(__name__)

# Map graph execution status to Cell status
_STATUS_MAP = {
    "SUCCESS": "pass",
    "FAILED": "error",
    "SKIPPED": "error",
}


def _resolve_target_in_run_scope(
    graph_execution_id: UUID | None,
    config: dict[str, Any],
    *,
    using: str,
) -> tuple[dict[str, UUID], Any]:
    """Lock and verify dataset, column and row belong to the run's graph scope."""
    from agent_playground.models import GraphExecution
    from agent_playground.services.engine.output_sinks.scope import (
        SinkScopeError,
        resolve_cell_destination,
    )

    if not graph_execution_id:
        raise ValueError("CellOutputSink target is outside the run's organization")

    execution = (
        GraphExecution.no_workspace_objects.using(using)
        .select_related("graph_version__graph")
        .filter(
            id=graph_execution_id,
            graph_version__deleted=False,
            graph_version__graph__deleted=False,
        )
        .first()
    )
    if execution is None:
        raise ValueError("CellOutputSink target is outside the run's organization")

    graph = execution.graph_version.graph
    try:
        ids = resolve_cell_destination(
            config,
            graph.organization_id,
            graph.workspace_id,
            using=using,
            lock=True,
        )
    except SinkScopeError as exc:
        raise ValueError(str(exc)) from exc
    return ids, graph


class CellOutputSink(BaseOutputSink):
    """
    Writes node output to a model_hub.Cell.

    On SUCCESS: stores the output value with status=PASS.
    On FAILED: stores error info in value and reason in value_infos with status=ERROR.

    Status cascade (column → experiment_dataset → experiment) is NOT handled here.
    The Temporal workflow calls check_and_update_column_status at the right time
    (after all rows complete), same pattern as ProcessPromptWorkflow.
    """

    def validate_config(self, config: dict[str, Any]) -> None:
        required = ("dataset_id", "column_id", "row_id")
        missing = [k for k in required if k not in config]
        if missing:
            raise ValueError(f"CellOutputSink missing required config keys: {missing}")

    def store(self, context: OutputSinkContext) -> None:
        # Import here to avoid circular imports at module load time
        from django.db import router, transaction

        from model_hub.models.develop_dataset import Cell

        using = router.db_for_write(Cell)
        with transaction.atomic(using=using):
            ids, graph = _resolve_target_in_run_scope(
                context.graph_execution_id, context.config, using=using
            )
            dataset_id = ids["dataset_id"]
            column_id = ids["column_id"]
            row_id = ids["row_id"]
            output_key = context.config.get("output_key")

            # Guard: don't overwrite cleanup state if experiment was cancelled
            # while the graph execution activity's thread was in-flight, and
            # verify the referenced experiment belongs to the graph's scope.
            experiment_id = context.config.get("experiment_id")
            if experiment_id:
                import uuid as _uuid

                from model_hub.models.experiments import ExperimentsTable
                from model_hub.services.experiment_utils import is_experiment_cancelled

                exp_uuid = _uuid.UUID(str(experiment_id))
                in_scope = (
                    ExperimentsTable.no_workspace_objects.using(using)
                    .filter(
                        pk=exp_uuid,
                        dataset__organization_id=graph.organization_id,
                        dataset__workspace_id=graph.workspace_id,
                        dataset__deleted=False,
                    )
                    .exists()
                )
                if not in_scope:
                    raise ValueError("Experiment is outside the graph scope.")
                if is_experiment_cancelled(exp_uuid):
                    logger.info(
                        "cell_output_sink_skipped_cancelled",
                        dataset_id=dataset_id,
                        column_id=column_id,
                        row_id=row_id,
                    )
                    return

            cell_status = _STATUS_MAP.get(context.status, "pass")

            if context.status == "SUCCESS":
                # Extract value from outputs
                if output_key and output_key in context.outputs:
                    value = context.outputs[output_key]
                elif context.outputs:
                    value = next(iter(context.outputs.values()))
                else:
                    value = ""

                # Serialize non-string values
                if value is not None and not isinstance(value, str):
                    value = json.dumps(value)

                value_infos = context.metadata if context.metadata else {}
            else:
                # FAILED — store error info
                error_msg = (
                    context.metadata.get("error", "") if context.metadata else ""
                )
                if not error_msg and context.outputs:
                    error_msg = str(next(iter(context.outputs.values()), ""))
                value = error_msg
                value_infos = {"reason": error_msg}

            cells = Cell.all_objects.using(using).filter(
                dataset__organization_id=graph.organization_id,
                dataset__workspace_id=graph.workspace_id,
                dataset__deleted=False,
                column__dataset_id=dataset_id,
                column__deleted=False,
                row__dataset_id=dataset_id,
                row__deleted=False,
            )
            cells.update_or_create(
                column_id=column_id,
                row_id=row_id,
                dataset_id=dataset_id,
                defaults={
                    "value": str(value) if value else "",
                    "value_infos": json.dumps(value_infos),
                    "status": cell_status,
                    "deleted": False,
                },
            )

            logger.info(
                "cell_output_sink_stored",
                node_id=context.node_id,
                node_name=context.node_name,
                dataset_id=dataset_id,
                column_id=column_id,
                row_id=row_id,
                status=cell_status,
            )


register_sink("cell", CellOutputSink())

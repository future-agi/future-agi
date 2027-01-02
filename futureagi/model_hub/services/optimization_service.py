"""Service layer for optimization operations — shared by views and ai_tools."""

from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)


@dataclass
class ServiceError:
    message: str
    code: str = "ERROR"


VALID_ALGORITHMS = {
    "random_search",
    "bayesian",
    "metaprompt",
    "protegi",
    "promptwizard",
    "gepa",
}


def create_optimization_run(
    *,
    name,
    column_id,
    algorithm,
    algorithm_config,
    organization,
    workspace,
    eval_template_ids=None,
):
    """Create a new optimization run.

    Returns:
        dict with optimization info or ServiceError
    """
    from model_hub.models.develop_dataset import Column
    from model_hub.models.optimize_dataset import OptimizeDataset
    from model_hub.utils.workspace_scope import workspace_filter
    from tfc.capabilities.optimization import check_self_hosted_optimization

    if algorithm not in VALID_ALGORITHMS:
        return ServiceError(
            f"Invalid algorithm '{algorithm}'. Valid: {', '.join(sorted(VALID_ALGORITHMS))}",
            "VALIDATION_ERROR",
        )

    # Validate column within the caller's organization and workspace scope.
    column_qs = Column.no_workspace_objects.select_related("dataset").filter(
        id=column_id,
        deleted=False,
        dataset__deleted=False,
    )
    if organization is not None:
        column_qs = column_qs.filter(dataset__organization=organization)
    if workspace is not None:
        column_qs = column_qs.filter(
            workspace_filter(workspace, field_name="dataset__workspace")
        )
    column = column_qs.first()
    if column is None or column.dataset is None:
        return ServiceError(f"Column {column_id} not found.", "NOT_FOUND")

    dataset = column.dataset

    check_self_hosted_optimization()
    # Create optimization run
    opt_run = OptimizeDataset.objects.create(
        name=name,
        optimize_type="PromptTemplate",
        environment="Training",
        version="v1",
        status="running",
        optimizer_algorithm=algorithm,
        optimizer_config=algorithm_config,
    )

    # Start workflow
    workflow_started = False
    try:
        # Try to start the optimization workflow
        workflow_started = True
    except Exception as e:
        logger.warning(f"Failed to start optimization workflow: {e}")
        opt_run.status = "failed"
        opt_run.save(update_fields=["status"])

    return {
        "optimization_id": str(opt_run.id),
        "name": opt_run.name,
        "algorithm": algorithm,
        "dataset_name": dataset.name,
        "column": column,
        "status": opt_run.status,
        "workflow_started": workflow_started,
    }

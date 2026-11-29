"""The evaluator link is workspace-wide; a queue's optional project is metadata."""

from tracer.models.custom_eval_config import CustomEvalConfig


def available_queue_evaluators(organization_id, workspace_id):
    if not organization_id:
        return CustomEvalConfig.objects.none()
    return CustomEvalConfig.objects.filter(
        deleted=False,
        project__deleted=False,
        project__organization_id=organization_id,
        project__workspace_id=workspace_id,
    ).select_related("project", "eval_template")


def usable_queue_evaluator(queue):
    if not queue.custom_eval_config_id:
        return None
    return (
        available_queue_evaluators(queue.organization_id, queue.workspace_id)
        .filter(pk=queue.custom_eval_config_id)
        .first()
    )

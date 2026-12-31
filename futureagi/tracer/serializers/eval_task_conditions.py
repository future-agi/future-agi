"""Shared validation for task execution dependencies."""

from contextlib import contextmanager
from typing import Any, cast

from rest_framework import serializers

from tracer.models.eval_task import EvalTask
from tracer.serializers.eval_task_webhook import WebhookConditionSerializer


@contextmanager
def lock_task_graph(instance=None, project=None):
    """Always lock projects (in ID order) before any task rows."""
    from django.db import transaction

    from tracer.models.project import Project

    old_project_id = getattr(instance, "project_id", None)
    project_ids = {
        value
        for value in (old_project_id, getattr(project, "id", None))
        if value is not None
    }
    with transaction.atomic():
        list(
            Project.no_workspace_objects.filter(id__in=project_ids)
            .order_by("id")
            .select_for_update(no_key=True, of=("self",))
        )
        if instance is not None:
            instance.refresh_from_db()
            # A concurrent move may have changed the lock set while we waited.
            # Reject rather than acquiring another project out of order.
            if instance.project_id != old_project_id:
                raise serializers.ValidationError(
                    {"project": "Task project changed; reload and retry."}
                )
        yield


class RunConditionSerializer(WebhookConditionSerializer):
    task_id = serializers.UUIDField()

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "task_id" not in attrs:
            raise serializers.ValidationError("An upstream task is required.")
        attrs["task_id"] = str(attrs["task_id"])
        return attrs


def validate_run_condition(attrs, instance=None):
    from tracer.services.eval_tasks.gates import validate_dependency

    project = attrs.get("project", getattr(instance, "project", None))
    if instance is not None and any(key in attrs for key in ("project", "evals")):
        evals = attrs.get("evals")
        if evals is None:
            evals = instance.evals.all()
        eval_ids = {str(getattr(config, "id", config)) for config in evals}
        # A condition names a task of its own project only, so the dependents
        # are read inside this project.
        incoming = EvalTask.no_workspace_objects.filter(
            project_id=instance.project_id,
            run_condition__task_id=str(instance.id),
            deleted=False,
        ).values_list("name", "project_id", "run_condition")
        for name, project_id, rule in incoming:
            if (
                project is None
                or project_id != project.id
                or not rule
                or str(rule["eval_config_id"]) not in eval_ids
            ):
                raise serializers.ValidationError(
                    {
                        "run_condition": (
                            f"The run condition of task '{name}' reads an "
                            "evaluation of this task. Change that condition first."
                        )
                    }
                )

    # An edit that touches none of these cannot break the saved condition, and
    # a rename must not fail because the task it names was deleted since.
    if instance is not None and not attrs.keys() & {
        "run_condition",
        "project",
        "row_type",
    }:
        return
    condition = attrs.get("run_condition", getattr(instance, "run_condition", None))
    if not condition:
        return
    row_type = attrs.get("row_type", getattr(instance, "row_type", None))
    if row_type == "sessions":
        # A session result is per conversation revision; until the gate can
        # match the downstream revision, a stale upstream result could allow
        # a paid run.
        raise serializers.ValidationError(
            {"run_condition": "Run conditions are not yet available for session tasks."}
        )
    upstream = EvalTask.no_workspace_objects.filter(
        id=condition["task_id"], project=project, deleted=False
    ).first()
    if upstream is None:
        raise serializers.ValidationError(
            {
                "run_condition": (
                    "The task this condition reads is not in this project. Choose "
                    "another task, or clear the run condition."
                )
            }
        )
    # The gate looks up upstream results by target type, so a mismatch would
    # leave every downstream row waiting on a result that never exists.
    from tracer.services.eval_tasks.entries import _TARGET_TYPE

    if cast(dict[Any, Any], _TARGET_TYPE).get(upstream.row_type) != cast(
        dict[Any, Any], _TARGET_TYPE
    ).get(str(row_type or "spans")):
        raise serializers.ValidationError(
            {
                "run_condition": (
                    "Choose a task that evaluates the same type of rows as this "
                    "task: its result is looked up row by row."
                )
            }
        )
    if not upstream.evals.filter(
        id=condition["eval_config_id"], project=project
    ).exists():
        raise serializers.ValidationError(
            {
                "run_condition": (
                    "The chosen evaluation is not on that task. Choose one of its "
                    "evaluations."
                )
            }
        )

    def next_task(task_id):
        rule = (
            EvalTask.no_workspace_objects.filter(
                id=task_id, project=project, deleted=False
            )
            .values_list("run_condition", flat=True)
            .first()
        )
        return rule.get("task_id") if rule else None

    try:
        validate_dependency(
            getattr(instance, "id", None),
            project.id,
            upstream.id,
            upstream.project_id,
            next_task,
        )
    except ValueError as exc:
        raise serializers.ValidationError({"run_condition": str(exc)}) from exc

"""Stage an edited prompt as a new variant through native subset admission."""

from copy import deepcopy
from uuid import uuid4

from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Column
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentPromptConfig
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.models.run_prompt import PromptVersion
from model_hub.services.experiment_run_read import plan_identities
from model_hub.services.experiment_submit import stage_subset_submission
from model_hub.services.native_run_binding import (
    snapshot_examples,
    validate_run_references,
)


def stage_iteration(experiment, parent, data, workspace, *, actor=None):
    """``actor`` is the person who asked for the run (see stage_submission)."""
    binding = get_object_or_404(
        NativeRunBinding.objects.select_related("snapshot", "variant", "output_column"),
        run=parent,
        snapshot__experiment=experiment,
    )
    validate_run_references(binding, parent, experiment.dataset)
    if parent.task_kind != "prompt" or not parent.prompt_version_id:
        raise ValidationError("Only native prompt runs support iteration.")
    version = get_object_or_404(
        PromptVersion.no_workspace_objects.select_related("original_template"),
        pk=parent.prompt_version_id,
        deleted=False,
    )
    original = get_object_or_404(
        ExperimentPromptConfig.no_workspace_objects,
        pk=binding.native_config_id,
        experiment_dataset=binding.variant,
        deleted=False,
    )
    snapshot = deepcopy(version.prompt_config_snapshot)
    prompt = (
        snapshot[0] if isinstance(snapshot, list) and len(snapshot) == 1 else snapshot
    )
    if not isinstance(prompt, dict) or not isinstance(prompt.get("messages"), list):
        raise ValidationError("This prompt snapshot cannot be edited.")
    model = deepcopy(parent.model_config.get("model", {}))
    if not model.get("name"):
        raise ValidationError("The parent has no pinned model.")
    model.setdefault("params", {})
    prompt_changed = False
    for change in data["changes"]:
        if change["axis"] == "prompt":
            index = int(change["field"].split(".")[1])
            if index >= len(prompt["messages"]) or not isinstance(
                prompt["messages"][index], dict
            ):
                raise ValidationError("Message index is outside the pinned prompt.")
            prompt["messages"][index]["content"] = change["value"]
            prompt_changed = True
        elif change["axis"] == "model":
            model["name"] = change["value"]
        else:
            model["params"][change["field"]] = change["value"]

    examples = snapshot_examples(binding.snapshot)
    by_example = {
        str(link.version_item.example_id): str(link.snapshot_row_id)
        for link in examples
    }
    scope = data["scope"]
    # "All" is every row the parent ran, as the page counts and prices it: the
    # parent may itself be a run on some of the rows.
    selected = (
        {str(entry["example_id"]) for entry in plan_identities(parent)}
        if scope["type"] == "all"
        else set(map(str, scope["row_ids"]))
    )
    if selected - set(by_example):
        # A foreign example must not disclose whether it exists in another tenant.
        from django.http import Http404

        raise Http404("Rows not found")
    rows = {by_example[example] for example in selected}
    if scope["type"] == "failed":
        from model_hub.services.dataset_failed_filters import rerun_failed_rows_for

        rows &= rerun_failed_rows_for(
            binding.snapshot,
            str(binding.variant_id),
            [binding.output_column_id],
            rows,
            examples,
            [str(parent.pk)],
            {},
        )
    if not rows:
        raise ValidationError("No rows match the requested scope.")

    # All validation precedes writes. The caller's transaction rolls back both
    # the new variant and prompt version if native admission refuses the plan.
    if prompt_changed:
        version = PromptVersion.no_workspace_objects.create(
            original_template=version.original_template,
            template_version=f"iterate-{uuid4()}",
            prompt_config_snapshot=snapshot,
            variable_names=deepcopy(version.variable_names),
            placeholders=deepcopy(version.placeholders),
            is_default=False,
            is_draft=False,
        )
    variant = ExperimentDatasetTable.no_workspace_objects.create(
        experiment=experiment,
        name="Iteration",
    )
    config = ExperimentPromptConfig.no_workspace_objects.create(
        experiment_dataset=variant,
        prompt_template=version.original_template,
        prompt_version=version,
        name="Iteration",
        model=model["name"],
        model_params=model["params"],
        configuration={"tools": deepcopy(parent.model_config.get("tools", []))},
        output_format=original.output_format,
    )
    output = Column.no_workspace_objects.create(
        dataset_id=experiment.snapshot_dataset_id,
        name=f"Iteration {variant.pk}",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(variant.pk),
    )
    variant.columns.add(output)
    from model_hub.views.experiments import (
        _build_and_save_v2_column_order,
        _precreate_eval_columns_for_configs,
    )

    _precreate_eval_columns_for_configs(experiment, [str(config.pk)], [])
    _build_and_save_v2_column_order(experiment, experiment.snapshot_dataset)
    selection = {
        "cells": [{"column_id": str(output.pk), "row_id": row} for row in sorted(rows)]
    }
    state = stage_subset_submission(experiment, selection, workspace, actor=actor)
    if state is None:
        raise ValidationError("This run does not support native iteration.")
    child = NativeRunBinding.objects.get(
        variant=variant,
        execution_id=state["admission_id"],
    ).run
    return state, child

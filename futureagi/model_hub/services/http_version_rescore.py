"""Admit one selected HTTP receipt set through the existing scoring worker."""

from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.native_run_binding import (
    native_output_sources,
    run_examples,
    validate_run_references,
)


def stage_http_version_rescore(experiment, data, workspace, execution_key):
    from model_hub.services.experiment_submit import (
        ACTIVE_SUBSET_REFUSAL,
        ExecutionKeyConflict,
        keyed_submission,
        run_is_going,
        stage_submission,
    )

    ids = data.get("source_ids", [])
    bindings = list(
        NativeRunBinding.objects.select_related(
            "run__dataset_version",
            "snapshot",
            "variant",
            "output_column",
        ).filter(run_id__in=ids, run__experiment=experiment, run__deleted=False)
    )
    http = [
        binding
        for binding in bindings
        if (binding.variant.legacy_prompt_config or {}).get("target_type") == "http"
    ]
    if not http:
        return None
    if len(ids) != 1 or len(http) != 1 or data.get("cells") or data.get("failed_only"):
        raise RunWriteError("Select one complete stored HTTP run for version scoring")
    binding = http[0]
    parent = binding.run
    if parent.completed_at is None:
        raise RunWriteError("Selected HTTP run is not terminal")
    validate_run_references(binding, parent, experiment.dataset, retired_ok=True)
    links = run_examples(binding, parent)
    sources = native_output_sources(
        binding.snapshot,
        binding.variant,
        binding.output_column,
        links,
        parent_runs={str(link.snapshot_row_id): str(parent.id) for link in links},
    )
    normalized = {
        "source_ids": [str(parent.id)],
        "user_eval_metric_ids": sorted(map(str, data["user_eval_metric_ids"])),
        "evaluator_version_ids": {
            str(key): str(value) for key, value in data["evaluator_version_ids"].items()
        },
        "evaluation_sources": sources,
        "max_concurrent_rows": data.get("max_concurrent_rows", 10),
    }
    previous = keyed_submission(experiment, normalized, "subset", execution_key)
    if previous is not None:
        return previous
    if run_is_going(experiment):
        raise ExecutionKeyConflict(ACTIVE_SUBSET_REFUSAL)
    return stage_submission(
        experiment,
        normalized,
        "subset",
        authorized_workspace=workspace,
        execution_key=execution_key,
        native_eval_only=True,
        evaluator_metric_ids=normalized["user_eval_metric_ids"],
        http_evaluation_parent=binding,
        eval_only=True,
        eval_template_ids=normalized["user_eval_metric_ids"],
        dataset_id=str(binding.snapshot.snapshot_dataset_id),
        edt_ids=[str(binding.variant_id)],
        prompt_config_ids=[],
        agent_config_ids=[],
        max_concurrent_rows=normalized["max_concurrent_rows"],
    )

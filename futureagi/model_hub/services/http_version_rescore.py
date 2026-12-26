"""Admit selected HTTP receipt sets through the existing scoring worker."""

from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.native_run_binding import (
    native_output_sources,
    run_examples,
    validate_run_references,
)


def stage_http_version_rescore(experiment, data, workspace, execution_key, actor=None):
    """Score the stored answers of the named endpoint runs, or of their named
    rows, again: with the versions the request picked, else as the evaluations
    are saved now. No request is sent to an endpoint. None without such a run.

    ``actor`` is the person who asked for it (see stage_submission).
    """
    from model_hub.services.experiment_submit import (
        ACTIVE_SUBSET_REFUSAL,
        HTTP_SCORED_WHEN_SENT,
        ExecutionKeyConflict,
        evaluators_without_version,
        keyed_submission,
        run_is_going,
        stage_submission,
    )

    cells = data.get("cells", [])
    ids = {str(value) for value in data.get("source_ids", [])} or {
        str(cell["run_id"]) for cell in cells if "run_id" in cell
    }
    bindings = list(
        NativeRunBinding.objects.select_related(
            "run__dataset_version",
            "snapshot",
            "variant",
            "output_column",
        )
        .filter(run_id__in=ids, run__experiment=experiment, run__deleted=False)
        .order_by("run__ordinal", "id")
    )
    http = [
        binding
        for binding in bindings
        if (binding.variant.legacy_prompt_config or {}).get("target_type") == "http"
    ]
    if not http:
        return None
    if len(bindings) != len(ids) or data.get("failed_only"):
        raise RunWriteError("Selected stored run not found in this experiment.")
    if len(http) != len(bindings):
        raise RunWriteError(
            "Re-score the endpoint runs and the other runs one after the other."
        )
    if len({binding.variant_id for binding in http}) != len(http):
        raise RunWriteError("Select one run of each endpoint to re-score.")
    metric_ids = sorted({str(value) for value in data["user_eval_metric_ids"]})
    if evaluators_without_version(experiment) & set(metric_ids):
        # A stored answer is scored in a recorded run, which can't hold it.
        raise ValueError(HTTP_SCORED_WHEN_SENT)
    parents, sources = [], {}
    for binding in http:
        parent = binding.run
        if parent.completed_at is None:
            raise RunWriteError("Wait until the run has finished, then re-score it.")
        validate_run_references(binding, parent, experiment.dataset, retired_ok=True)
        links = run_examples(binding, parent)
        if cells:
            wanted = _named_examples(cells, binding)
            links = [
                link for link in links if str(link.version_item.example_id) in wanted
            ]
            if len(links) != len(wanted):
                raise RunWriteError(
                    "Results cell not found in the bound experiment run."
                )
        sources[str(parent.id)] = native_output_sources(
            binding.snapshot,
            binding.variant,
            binding.output_column,
            links,
            parent_runs={str(link.snapshot_row_id): str(parent.id) for link in links},
        )
        parents.append((binding, links))
    normalized = {
        "source_ids": sorted(ids),
        "user_eval_metric_ids": metric_ids,
        "evaluator_version_ids": {
            str(key): str(value)
            for key, value in (data.get("evaluator_version_ids") or {}).items()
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
        actor=actor,
        native_eval_only=True,
        evaluator_metric_ids=metric_ids,
        http_evaluation_parents=parents,
        eval_only=True,
        eval_template_ids=metric_ids,
        dataset_id=str(http[0].snapshot.snapshot_dataset_id),
        edt_ids=sorted(str(binding.variant_id) for binding in http),
        prompt_config_ids=[],
        agent_config_ids=[],
        max_concurrent_rows=normalized["max_concurrent_rows"],
    )


def _named_examples(cells, binding):
    """The example ids the request's cells name on this run's output column."""
    wanted = set()
    for cell in cells:
        if str(cell.get("run_id")) != str(binding.run_id):
            continue
        if str(cell["column_id"]) != str(binding.output_column_id):
            raise RunWriteError("Results cell not found in the bound experiment run.")
        wanted.add(str(cell["example_id"]))
    return wanted

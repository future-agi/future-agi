"""Explicit execution doors, independent of feedback/adoption capabilities."""

from model_hub.models.native_experiment_runs import NativeRunBinding


class BoundRuns:
    """Which of these runs have a native binding, read once, on the first ask."""

    def __init__(self, runs):
        self._runs = runs
        self._bound = None

    def __contains__(self, run_id):
        if self._bound is None:
            self._bound = set(
                NativeRunBinding.objects.filter(
                    run_id__in=[run.id for run in self._runs]
                ).values_list("run_id", flat=True)
            )
        return run_id in self._bound


def version_action(run, pin, metric, target, bound=None):
    """`bound`: a BoundRuns holding this run, so callers acting for many runs
    look their native bindings up once, not once per run."""
    action = {
        "kind": None,
        "metric_id": pin["metric_id"],
        "experiment_id": str(run.experiment_id) if run.experiment_id else None,
        "reason": None,
    }
    if target is None:
        action["reason"] = "No saved target version is available."
    elif metric.deleted or metric.template.deleted:
        action["reason"] = "This evaluation binding is archived."
    elif run.status not in {"completed", "partial", "failed"}:
        action["reason"] = "Wait for this run to finish before re-scoring."
    elif (
        run.id in bound
        if bound is not None
        else NativeRunBinding.objects.filter(run=run).exists()
    ):
        action["kind"] = "experiment"
    elif run.task_kind == "external":
        template = metric.template
        mapping = (pin.get("binding_config") or {}).get("mapping")
        config = {**(template.config or {}), **(target.config_snapshot or {})}
        if template.template_type != "single" or template.eval_type not in {
            "llm",
            "code",
        }:
            action["reason"] = (
                "This evaluation is recorded externally, not server-executable."
            )
        elif (
            not isinstance(mapping, dict)
            or not mapping
            or any(
                not isinstance(value, str)
                or value.split(".", 1)[0] not in {"input", "expected", "output"}
                for value in mapping.values()
            )
        ):
            action["reason"] = (
                "This run did not record executable stored-input mappings."
            )
        elif (
            config.get("run_prompt_column")
            or config.get("eval_type_id") == "AgentEvaluator"
        ):
            action["reason"] = (
                "This evaluation requires producer execution, not stored outputs."
            )
        elif run.status != "completed":
            action["reason"] = (
                "Stored external scoring requires completed parent items."
            )
        elif any(
            isinstance(example, dict)
            and "id" in example
            and "input" not in example
            and "output" not in example
            for example in config.get("few_shot_examples") or []
        ):
            action["reason"] = "Stored external scoring requires literal examples."
        else:
            action["kind"] = "external"
    else:
        action["reason"] = "This run has no stored-output execution binding."
    return action

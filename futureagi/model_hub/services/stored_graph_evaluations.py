"""Score sealed graph terminals without allocating or executing a producer."""

from copy import deepcopy

from model_hub.services.experiment_run_writes import (
    _RESULT_FIELDS,
    _RUN_KEY,
    RunWriteError,
    _digest,
    _terminal_payload,
)


def carried_graph_evidence(item, outputs, seen=()):
    """Bind carried terminals to the selected parent, not caller row metadata."""
    from model_hub.models.experiments import ExperimentRunItem

    identity = item.run.metadata["native_identity"]
    if item.run.task_kind != "graph" or identity.get("execution_mode") != "eval_only":
        raise RunWriteError("Only graph scoring children may carry terminal evidence")
    refs = identity.get("evaluation_sources", {})
    parent = (
        ExperimentRunItem.no_workspace_objects.select_related("run")
        .filter(
            pk__in=[ref["item_id"] for ref in refs.values()],
            run_id=identity.get("selected_parent_run_id"),
            run__dataset_version_id=item.run.dataset_version_id,
            run__experiment_id=item.run.experiment_id,
            example_id=item.example_id,
            trial_number=item.trial_number,
            deleted=False,
            run__deleted=False,
        )
        .first()
    )
    ref = next(
        (ref for ref in refs.values() if parent and ref["item_id"] == str(parent.id)),
        None,
    )
    if parent is None or ref is None:
        raise RunWriteError("Selected graph parent receipt is unavailable")
    expected = graph_outputs(parent, seen)
    receipt = parent.metadata[_RUN_KEY]["result_receipt"]
    if (
        ref["run_id"] != str(parent.run_id)
        or ref["receipt_hash"] != receipt["payload_hash"]
        or ref["output_hash"]
        != _digest({"output": parent.output, "error": parent.error})
        or ref["status"] != parent.status
        or ref.get("graph_outputs_hash") != _digest(expected)
        or outputs != expected
    ):
        raise RunWriteError("Stored graph evidence does not match the selected receipt")
    return {
        "schema": "stored_graph/v1",
        "parent": deepcopy(ref),
        "outputs": deepcopy(expected),
    }


def graph_outputs(item, seen=()):
    """Read producer evidence or a verified child receipt, never caller metadata."""
    if item.pk in seen or len(seen) >= 64:
        raise RunWriteError("Selected graph evidence ancestry is invalid")
    seen = (*seen, item.pk)
    identity = item.run.metadata["native_identity"]
    plan = identity.get("graph_plan", {})
    terminals = plan.get("terminal_column_ids", [])
    receipt = (item.metadata or {}).get(_RUN_KEY, {}).get("result_receipt", {})
    evidence = receipt.get("graph_evidence")
    payload = _terminal_payload(
        {key: getattr(item, key) for key in _RESULT_FIELDS},
        graph_evidence=evidence,
    )
    if (
        item.run.task_kind != "graph"
        or item.status not in {"completed", "failed"}
        or not receipt.get("receipt_key")
        or receipt.get("payload_hash") != _digest(payload)
    ):
        raise RunWriteError("Selected graph output has no intact terminal receipt")
    if identity.get("execution_mode") == "eval_only":
        if not isinstance(evidence, dict) or evidence != carried_graph_evidence(
            item,
            evidence.get("outputs"),
            seen,
        ):
            raise RunWriteError("Selected graph scoring receipt is incomplete")
        stored = evidence["outputs"]
    elif identity.get("execution_mode") == "graph" and evidence is None:
        state = (item.metadata or {}).get("native_graph", {})
        if not state.get("sealed"):
            raise RunWriteError("Selected graph output has no sealed terminal evidence")
        nodes = state.get("node_results", {})
        stored = {}
        for node_id, column in plan.get("node_column_mapping", {}).items():
            if column not in terminals:
                continue
            node = nodes.get(node_id)
            if not isinstance(node, dict):
                raise RunWriteError("Selected graph terminal evidence is incomplete")
            stored[column] = {
                "output": next(iter(node.get("outputs", {}).values()), ""),
                "messages": node.get("prompt_messages"),
            }
    else:
        raise RunWriteError("Selected graph receipt has an invalid execution mode")
    if not terminals or set(stored) != set(terminals):
        raise RunWriteError("Selected graph terminal evidence is incomplete")
    return deepcopy(stored)


class StoredGraphEvaluation:
    """The evaluator-only worker's per-metric adapter for all pinned terminals."""

    def __init__(self, *, dataset, run, binding, pin):
        from model_hub.views.eval_runner import NativeEvaluationRunner

        self.dataset, self.run, self.pin = dataset, run, pin
        self.evaluators = {
            column: NativeEvaluationRunner(
                dataset=dataset,
                run=run,
                binding=binding,
                pin=pin,
                output_column_id=column,
            )
            for column in run.metadata["native_identity"]["graph_plan"][
                "terminal_column_ids"
            ]
        }

    def prepare_native_rows(self, rows):
        for evaluator in self.evaluators.values():
            evaluator.prepare_native_rows(rows)

    def record_upstream_failure(self, row_id, **kwargs):
        for evaluator in self.evaluators.values():
            evaluator.record_upstream_failure(row_id, **kwargs)

    def _outcomes(self, callback):
        outcomes = [
            {**callback(column, evaluator), "output_column_id": column}
            for column, evaluator in self.evaluators.items()
        ]
        return (
            outcomes[0]
            if len(outcomes) == 1
            else {
                "metric_id": self.pin["metric_id"],
                "evaluator_version_id": self.pin["evaluator_version_id"],
                "status": "not_assessed",
                "reason": "per_terminal_outcomes",
                "terminal_results": outcomes,
            }
        )

    def record_execution_failure(self, row_id):
        return self._outcomes(
            lambda column, evaluator: evaluator.record_execution_failure(row_id)
        )

    def evaluate_native_row(self, row_id, *, values, columns, **unused):
        from model_hub.services.native_run_recording import evaluation_output

        source = evaluation_output(
            dataset=self.dataset,
            run_id=self.run.id,
            snapshot_row_id=row_id,
        )["graph_outputs"]

        def evaluate(column, evaluator):
            return evaluator.evaluate_native_row(
                row_id,
                values=values,
                columns=columns,
                output=source[column]["output"],
                messages=source[column]["messages"],
            )

        return self._outcomes(evaluate)

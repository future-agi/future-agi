"""Evaluator-engine adapter for decision-tree templates.

Decision trees have a model-hub execution engine because they can call other
workspace evaluators and persist a path.  Dataset and playground entry points
still use the common evaluator registry, so this small adapter translates the
tree result to the normal ``BatchRunResult`` shape consumed by those callers.
"""

from __future__ import annotations

from typing import Any, cast

from agentic_eval.core_evals.fi_utils.evals_result import BatchRunResult, EvalResult


class DecisionTreeEvaluator:
    """Run one saved decision tree through the scoped DAG executor."""

    name = "DecisionTreeEvaluator"
    display_name = "Decision tree"

    def __init__(
        self,
        *,
        dag=None,
        organization_id=None,
        workspace_id=None,
        tree_name="decision-tree",
        tree_model=None,
        pass_threshold=0.5,
        **_ignored,
    ):
        self.dag = dag or {}
        self.organization_id = organization_id
        self.workspace_id = workspace_id
        self.tree_name = tree_name
        self.tree_model = tree_model
        self.pass_threshold = float(pass_threshold)

    def _scope(self):
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace

        if not self.organization_id:
            return None, None
        org = Organization.objects.filter(id=self.organization_id).first()
        workspace = (
            Workspace.objects.filter(id=self.workspace_id, organization=org).first()
            if self.workspace_id and org is not None
            else None
        )
        return org, workspace

    def run(self, **inputs):
        from model_hub.services.agent_engine_groups import settle_group_inside
        from model_hub.services.dag_eval_runs import TreeCalls

        profile = settle_group_inside(self.organization_id, [{"dag": self.dag}])
        org, workspace = self._scope()
        output = inputs.pop("output", "")
        calls = TreeCalls(org, workspace, self.tree_name, self.tree_model)
        result = calls.execute(
            self.dag,
            output=output,
            values=inputs,
            threshold=self.pass_threshold,
        )

        passed = result.get("passed")
        skipped = result.get("skipped")
        metadata: dict[str, Any] = {
            "dag": {
                "path": result.get("path", []),
                "path_key": result.get("path_key"),
                "path_label": result.get("path_label"),
                "leaf": result.get("leaf"),
            }
        }
        if skipped:
            metadata["status"] = "skipped"
        if profile:
            # Where a single agent judge has it, so that a copy of the result still
            # says how it was graded (``agent_engine_groups``).
            metadata["agent_metadata"] = {"profile": profile}
        score = result.get("score")
        metrics = [{"id": "score", "value": score}] if score is not None else []
        value = result.get("value")
        # A dict in ``data`` is the standard function-eval shape used by both
        # dataset and playground formatters; ``failure`` is the inverse of the
        # tree verdict and therefore preserves a false/zero score correctly.
        data = {"result": value, "passed": passed, **metadata["dag"]}
        entry: dict[str, Any] = {
            "name": self.name,
            "display_name": self.display_name,
            "data": data,
            "failure": None if passed is None else not passed,
            "reason": result.get("reason") or skipped or "",
            "runtime": result.get("latency_ms", 0),
            "model": self.tree_model,
            "metadata": metadata,
            "metrics": metrics,
            "datapoint_field_annotations": None,
        }
        return BatchRunResult(eval_results=[cast(EvalResult, entry)])

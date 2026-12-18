"""Runner for eval nodes: runs each configured evaluator on the node's inputs."""

from __future__ import annotations

from typing import Any

import structlog

from agent_playground.services.engine.node_runner import BaseNodeRunner, register_runner
from agent_playground.templates.eval_node import EVAL_TEMPLATE_NAME, PASSTHROUGH_PORT

logger = structlog.get_logger(__name__)

BILLING_SOURCE = "agent_playground"


class EvalRunner(BaseNodeRunner):
    """Runs every evaluator in config["evaluators"]; any error fails the node."""

    def run(
        self,
        config: dict[str, Any],
        inputs: dict[str, Any],
        execution_context: dict[str, Any],
    ) -> dict[str, Any]:
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace
        from agent_playground.services.engine.utils.eval_node_config import (
            eval_config,
            evaluator_inputs,
            port_value,
            resolve_evaluators,
            uuid_or_none,
        )
        from agent_playground.services.engine.utils.json_path import nest_inputs
        from model_hub.utils.eval_input_validation import validate_eval_inputs
        from sdk.utils.evaluations import run_billed_eval
        from tfc.ee_gating import EEFeature, check_ee_feature

        organization_id = uuid_or_none(execution_context.get("organization_id"))
        organization = (
            Organization.objects.filter(id=organization_id).first()
            if organization_id
            else None
        )
        if organization is None:
            raise ValueError("Eval nodes need an organization")
        node_id = str(execution_context.get("node_id") or "")
        if not node_id:
            raise ValueError("Eval nodes need a node id")
        workspace_id = uuid_or_none(execution_context.get("workspace_id"))
        workspace = (
            Workspace.objects.filter(id=workspace_id, organization=organization).first()
            if workspace_id
            else None
        )

        resolved, errors = resolve_evaluators(
            config, organization.id, workspace_id, strict=True
        )
        if errors:
            raise ValueError("Invalid eval config: " + "; ".join(errors))

        # Gate, resolve and check every evaluator before the first billed call.
        prepared = []
        for item in resolved:
            if item.template.eval_type == "agent":
                check_ee_feature(EEFeature.AGENTIC_EVAL, org_id=str(organization.id))
            item_inputs = evaluator_inputs(item.spec, inputs)
            validate_eval_inputs(
                item.template, item_inputs, mapped_keys=item_inputs.keys()
            )
            prepared.append((item, item_inputs))

        outputs: dict[str, Any] = {}
        for item, item_inputs in prepared:
            runtime_config = eval_config(item.spec)
            result = run_billed_eval(
                item.template,
                item_inputs,
                item.spec.get("model"),
                organization,
                workspace,
                runtime_config,
                reference_id=node_id,
                source=BILLING_SOURCE,
                version_number=item.version.version_number if item.version else None,
            )
            value = port_value(
                result.get("value"),
                result.get("reason"),
                item.template,
                item.version,
                runtime_config,
            )
            if value["output"] is None:
                raise ValueError(f"Evaluator '{item.spec['key']}' returned no result")
            outputs[item.spec["key"]] = value
            logger.info(
                "eval_node_evaluator_completed",
                node_id=node_id,
                evaluator=item.spec["key"],
                passed=value["passed"],
            )
        outputs[PASSTHROUGH_PORT] = nest_inputs(inputs)
        return outputs


register_runner(EVAL_TEMPLATE_NAME, EvalRunner())

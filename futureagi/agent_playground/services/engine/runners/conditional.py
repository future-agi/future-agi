"""Runner for the conditional (If/Else) node."""

from __future__ import annotations

from typing import Any

import structlog

from agent_playground.services.engine.node_runner import BaseNodeRunner, register_runner
from agent_playground.services.engine.utils.conditions import (
    config_errors,
    select_branch,
)
from agent_playground.services.engine.utils.json_path import nest_inputs
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE_NAME

logger = structlog.get_logger(__name__)


class ConditionalRunner(BaseNodeRunner):
    """Evaluate branch conditions and emit inputs under the selected branch port."""

    def run(
        self,
        config: dict[str, Any],
        inputs: dict[str, Any],
        execution_context: dict[str, Any],
    ) -> dict[str, Any]:
        errors = config_errors(config, strict=True)
        if errors:
            raise ValueError("Invalid conditional config: " + "; ".join(errors))

        branch = select_branch(config, inputs)
        logger.info(
            "conditional_branch_selected",
            node_id=execution_context.get("node_id"),
            branch=branch,
        )
        return {branch: nest_inputs(inputs)}


register_runner(CONDITIONAL_TEMPLATE_NAME, ConditionalRunner())

"""Runner for code_execution nodes: main() runs on the code executor."""

from typing import Any

from agent_playground.services.engine.node_runner import BaseNodeRunner, register_runner
from agent_playground.services.engine.utils.code_execution import (
    MAX_ERROR_CHARS,
    run_code,
)
from agent_playground.templates.code_execution import (
    CODE_EXECUTION_TEMPLATE_NAME,
    CODE_OUTPUT_KEY,
)


class CodeExecutionRunner(BaseNodeRunner):
    """Runs the node's code once; the return value of main() is `result`."""

    def run(
        self,
        config: dict[str, Any],
        inputs: dict[str, Any],
        execution_context: dict[str, Any],
    ) -> dict[str, Any]:
        result = run_code(
            config,
            inputs,
            organization_id=execution_context.get("organization_id"),
            workspace_id=execution_context.get("workspace_id"),
            node_id=execution_context.get("node_id"),
        )
        if not result.ok:
            message = result.error or "Code failed"
            if result.stderr:
                message = f"{message}\nstderr:\n{result.stderr[-MAX_ERROR_CHARS:]}"
            raise ValueError(message)
        return {CODE_OUTPUT_KEY: result.value}


register_runner(CODE_EXECUTION_TEMPLATE_NAME, CodeExecutionRunner())

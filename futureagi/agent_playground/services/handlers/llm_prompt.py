from __future__ import annotations

from typing import Any

from agent_playground.models.choices import PortDirection
from agent_playground.models.node import Node
from agent_playground.models.prompt_template_node import PromptTemplateNode
from agent_playground.services.handlers._registry import register_handler
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.services.node_crud import (
    _create_default_output_port_from_prompt,
    _create_input_ports_from_prompt,
    _create_ports_from_fe_array,
    _default_prompt_data,
    _resolve_or_create_pt_ptv,
)


class LLMPromptHandler(NodePortHandler):
    """Handler for LLM prompt nodes (DYNAMIC input_mode).

    Creates PromptTemplateNode, input ports from {{variables}} in prompt
    messages, and output ports from FE data or a default 'response' port.
    """

    accepts_prompt_template = True

    def handle(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
        skip_validation: bool = True,
    ) -> None:
        prompt_data = data.get("prompt_template")
        ports_data = data.get("ports", [])
        effective_prompt = prompt_data or _default_prompt_data()

        # Create PromptTemplate, PromptVersion, and PromptTemplateNode
        pt, pv = _resolve_or_create_pt_ptv(
            effective_prompt, node.name, user, organization, workspace
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=pt,
            prompt_version=pv,
        )

        # Input ports from prompt {{variables}}
        if prompt_data:
            _create_input_ports_from_prompt(node, prompt_data, skip_validation)

        # Output ports: FE-supplied (output-only since we get all the input ports from the PromptTemplate) or auto-generated default
        output_ports = [
            p for p in ports_data if p.get("direction") == PortDirection.OUTPUT
        ]
        if output_ports:
            _create_ports_from_fe_array(
                node,
                output_ports,
                organization=organization,
                workspace=workspace,
                skip_validation=skip_validation,
            )
        else:
            _create_default_output_port_from_prompt(
                node, effective_prompt, skip_validation
            )


register_handler(LLMPromptHandler(), template_name="llm_prompt")

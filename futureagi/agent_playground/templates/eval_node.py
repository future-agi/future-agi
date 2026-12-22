"""Evaluation node: runs eval templates on values from upstream nodes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from agent_playground.templates._registry import (
    TemplateDefinition,
    palette_hidden,
    register_template,
)

if TYPE_CHECKING:
    from agent_playground.models.node import Node

EVAL_TEMPLATE_NAME: Final = "eval"
# Output port that re-exposes the node's inputs so the node can sit inline.
PASSTHROUGH_PORT: Final = "passthrough"

EVAL_TEMPLATE: TemplateDefinition = {
    "name": EVAL_TEMPLATE_NAME,
    "display_name": "Evaluation",
    "description": (
        "Run evaluations on values from upstream nodes. Each evaluator writes "
        "{output, reason, passed} to its own output port; the node's inputs "
        "pass through on 'passthrough'."
    ),
    "icon": None,
    "categories": ["evaluation"],
    "input_definition": [],
    "output_definition": [],
    "input_mode": "dynamic",
    "output_mode": "dynamic",
    "config_schema": {
        "type": "object",
        "properties": {
            "evaluators": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["key", "eval_template_id"],
                    "properties": {
                        "key": {"type": "string"},
                        "eval_template_id": {"type": "string"},
                        "version_number": {"type": ["integer", "null"]},
                        "mapping": {"type": ["object", "null"]},
                        "model": {"type": ["string", "null"]},
                        "params": {"type": ["object", "null"]},
                        "pass_threshold": {"type": ["number", "null"]},
                    },
                },
            }
        },
    },
    # No builder form yet: kept off the palette.
    "ui": {"available": palette_hidden},
}

register_template(EVAL_TEMPLATE)


def is_eval_node(node: Node | None) -> bool:
    """True when the node runs the eval template."""
    return (
        node is not None
        and node.node_template is not None
        and node.node_template.name == EVAL_TEMPLATE_NAME
    )

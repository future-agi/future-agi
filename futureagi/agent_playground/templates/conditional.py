from __future__ import annotations

from typing import TYPE_CHECKING, Final

from agent_playground.templates._registry import TemplateDefinition, register_template

if TYPE_CHECKING:
    from agent_playground.models import Node

CONDITIONAL_TEMPLATE_NAME: Final = "conditional"


def is_conditional_node(node: Node | None) -> bool:
    """Return True when node uses the conditional template."""
    return (
        node is not None
        and node.node_template is not None
        and node.node_template.name == CONDITIONAL_TEMPLATE_NAME
    )


CONDITIONAL_TEMPLATE: TemplateDefinition = {
    "name": CONDITIONAL_TEMPLATE_NAME,
    "display_name": "If/Else",
    "description": (
        "Route the workflow based on conditions, values, or previous outputs. "
        "The first matching branch runs; otherwise Else."
    ),
    "icon": None,
    "categories": ["logic"],
    "input_definition": [],
    "output_definition": [],
    "input_mode": "dynamic",
    "output_mode": "dynamic",
    "config_schema": {
        "type": "object",
        "properties": {
            "branches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["id"],
                    "properties": {
                        "id": {"type": "string"},
                        "label": {"type": "string"},
                        "logical_operator": {"type": "string"},
                        "template_format": {
                            "type": "string",
                            "enum": ["mustache", "jinja2"],
                        },
                        "conditions": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "left": {"type": "string"},
                                    "operator": {"type": "string"},
                                    "right": {},
                                    "template_format": {
                                        "type": "string",
                                        "enum": ["mustache", "jinja2"],
                                    },
                                },
                            },
                        },
                    },
                },
            }
        },
    },
}

register_template(CONDITIONAL_TEMPLATE)

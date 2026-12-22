"""Evaluation node: runs eval templates on values from upstream nodes."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any, Final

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
MAX_EVALUATORS: Final = 10
# An evaluator key names its output port.
EVALUATOR_KEY_PATTERN: Final = r"[a-z][a-z0-9_]{0,39}"

# The validator copy, stored in the DB; the builder form adds the limits.
_STORED_CONFIG_SCHEMA: Final[dict[str, Any]] = {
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
}


def _form_config_schema() -> dict[str, Any]:
    schema = deepcopy(_STORED_CONFIG_SCHEMA)
    evaluators = schema["properties"]["evaluators"]
    evaluators["title"] = "Evals"
    evaluators["maxItems"] = MAX_EVALUATORS
    item = evaluators["items"]["properties"]
    item["key"].update(
        pattern=f"^{EVALUATOR_KEY_PATTERN}$", **{"not": {"const": PASSTHROUGH_PORT}}
    )
    item["version_number"]["minimum"] = 1
    # The same bounds as model_hub.utils.scoring.validate_pass_threshold.
    item["pass_threshold"].update(minimum=0, maximum=1)
    return schema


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
    "config_schema": deepcopy(_STORED_CONFIG_SCHEMA),
    "ui": {
        "presentation": {
            "icon": "eval",
            "color": "neutral",
            "palette_order": 20,
            "output_handles": "single",
            # One row: a column per input value and per evaluator; the
            # passthrough port repeats the inputs, so it is not shown.
            "run_output": {
                "layout": "columns",
                "ports": {"*": "eval-result", PASSTHROUGH_PORT: "hidden"},
                "summary": None,
            },
        },
        "form": {
            "config_schema": _form_config_schema(),
            "ui_schema": {"evaluators": {"ui:widget": "eval-picker"}},
            "default_config": {"evaluators": []},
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

"""Validate native graph nodes before an experiment snapshot is created."""

from agent_playground.models import Node

try:
    from agent_playground.services.engine.runners.deterministic_text import (
        validate_config,
    )
except ImportError:
    from typing import Any

    from jsonschema import Draft7Validator

    _DETERMINISTIC_TEXT_VALIDATOR = Draft7Validator(
        {
            "type": "object",
            "required": ["input_key"],
            "additionalProperties": False,
            "properties": {
                "input_key": {"type": "string", "minLength": 1, "maxLength": 255},
                "transform": {"enum": ["identity", "upper", "lower"]},
                "prefix": {"type": "string", "maxLength": 4096},
                "suffix": {"type": "string", "maxLength": 4096},
            },
        }
    )

    def validate_config(config: Any) -> None:
        if not _DETERMINISTIC_TEXT_VALIDATOR.is_valid(config):
            raise ValueError("Invalid deterministic_text config")


from tfc.utils.tenant_scope import scope_to_caller


def validate_nodes(request, versions):
    """Inspect only previously authorized graph versions in the caller's scope."""
    version_ids = [version.pk for version in versions]
    if not version_ids:
        return
    nodes = scope_to_caller(
        Node.no_workspace_objects.filter(
            graph_version_id__in=version_ids,
            node_template__name="deterministic_text",
            deleted=False,
        ),
        request,
        organization_field="graph_version__graph__organization",
        workspace_field="graph_version__graph__workspace",
    )
    for config in nodes.values_list("config", flat=True):
        validate_config(config)

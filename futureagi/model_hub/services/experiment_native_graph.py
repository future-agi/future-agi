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
    initial_ids = [version.pk for version in versions]
    if not initial_ids:
        return
    all_version_ids = set(initial_ids)
    for root_id in initial_ids:
        seen_for_root = {root_id}
        frontier = [root_id]
        while frontier:
            child_refs = scope_to_caller(
                Node.no_workspace_objects.filter(
                    graph_version_id__in=frontier,
                    ref_graph_version_id__isnull=False,
                    deleted=False,
                ),
                request,
                organization_field="graph_version__graph__organization",
                workspace_field="graph_version__graph__workspace",
            ).values_list("ref_graph_version_id", flat=True)
            next_frontier = list(
                dict.fromkeys(
                    ref_id
                    for ref_id in child_refs
                    if ref_id is not None and ref_id not in seen_for_root
                )
            )
            seen_for_root.update(next_frontier)
            if len(seen_for_root) > 100:
                raise ValueError("native graph definition closure exceeds its bound")
            frontier = next_frontier
        all_version_ids.update(seen_for_root)
    scoped = scope_to_caller(
        Node.no_workspace_objects.filter(
            graph_version_id__in=all_version_ids,
            node_template__name__in=(
                "deterministic_text",
                "http_request",
                "code_execution",
            ),
            deleted=False,
        ).select_related("node_template", "graph_version__graph"),
        request,
        organization_field="graph_version__graph__organization",
        workspace_field="graph_version__graph__workspace",
    )
    for node in scoped:
        template_name = (
            node.node_template.name if node.node_template is not None else ""
        )
        config = node.config or {}
        if template_name == "deterministic_text":
            validate_config(config)
        elif template_name == "http_request":
            from django.core.exceptions import ValidationError

            from agent_playground.services.http_request_config import (
                validate_http_request_config,
            )

            try:
                validate_http_request_config(config, complete=True)
            except ValidationError as exc:
                raise ValueError("; ".join(exc.messages) or str(exc)) from exc
        elif template_name == "code_execution":
            from agent_playground.services.engine.utils.code_execution import (
                code_config_errors,
            )
            from agent_playground.templates.code_execution import (
                CODE_NODE_DISABLED_MESSAGE,
                code_node_enabled,
            )

            if not code_node_enabled(node.graph_version.graph.organization_id):
                raise ValueError(CODE_NODE_DISABLED_MESSAGE)
            errors = code_config_errors(config, partial=False)
            if errors:
                raise ValueError("; ".join(errors))

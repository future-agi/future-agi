"""Tests for the code_execution node template definition."""
# ruff: noqa: F811

import pytest
from django.core.exceptions import ValidationError

from agent_playground.models import Node, NodeTemplate
from agent_playground.models.choices import NodeType
from agent_playground.templates import get_all_templates
from agent_playground.templates.code_execution import (
    CODE_EXECUTION_TEMPLATE,
    code_node_enabled,
)
from agent_playground.tests.code_node_helpers import (  # noqa: F401
    VALID_CONFIG,
    code_template,
)

REQUIRED_FIELDS = {
    "name",
    "display_name",
    "description",
    "icon",
    "categories",
    "input_definition",
    "output_definition",
    "input_mode",
    "output_mode",
    "config_schema",
}


@pytest.mark.unit
class TestCodeExecutionTemplate:
    def test_has_all_required_fields(self) -> None:
        assert set(CODE_EXECUTION_TEMPLATE.keys()) - {"ui"} == REQUIRED_FIELDS

    def test_registered_in_registry(self) -> None:
        templates = get_all_templates()
        assert templates["code_execution"] is CODE_EXECUTION_TEMPLATE

    def test_port_definitions_are_frozen_shape(self) -> None:
        assert CODE_EXECUTION_TEMPLATE["input_mode"] == "extensible"
        assert CODE_EXECUTION_TEMPLATE["input_definition"] == []
        assert CODE_EXECUTION_TEMPLATE["output_mode"] == "extensible"
        assert CODE_EXECUTION_TEMPLATE["output_definition"] == [
            {"key": "result", "data_schema": {}}
        ]

    def test_config_schema_is_frozen_shape(self) -> None:
        assert CODE_EXECUTION_TEMPLATE["config_schema"] == {
            "type": "object",
            "properties": {
                "language": {"type": "string"},
                "code": {"type": "string"},
                "timeout_seconds": {"type": "integer"},
            },
            "required": ["language", "code"],
        }

    def test_db_creation_and_clean(self, db) -> None:
        stored = {k: v for k, v in CODE_EXECUTION_TEMPLATE.items() if k != "ui"}
        template = NodeTemplate.no_workspace_objects.create(**stored)
        template.clean()

    def test_schema_requires_language_and_code(
        self, graph_version, code_template
    ) -> None:
        missing_code = Node(
            graph_version=graph_version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="C",
            config={"language": "python"},
        )
        with pytest.raises(ValidationError, match="Invalid config"):
            missing_code._validate_config_schema()

        valid_node = Node(
            graph_version=graph_version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="C",
            config=VALID_CONFIG,
        )
        valid_node._validate_config_schema()

        empty_draft = Node(
            graph_version=graph_version,
            node_template=code_template,
            type=NodeType.ATOMIC,
            name="C",
            config={},
        )
        empty_draft._validate_config_schema(partial=True)

    def test_flag_defaults_off(self, settings) -> None:
        assert settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED is False
        assert code_node_enabled() is False
        settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = True
        assert code_node_enabled() is True

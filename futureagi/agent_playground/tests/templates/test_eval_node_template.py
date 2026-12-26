"""Tests for the eval node template definition and helper."""

from __future__ import annotations

import jsonschema
import pytest
from django.core.exceptions import ValidationError

from agent_playground.models.choices import NodeType
from agent_playground.models.node import Node
from agent_playground.templates import get_all_templates
from agent_playground.templates.eval_node import EVAL_TEMPLATE, is_eval_node


@pytest.mark.unit
class TestEvalTemplateDefinition:
    def test_registered(self):
        assert get_all_templates()["eval"] is EVAL_TEMPLATE

    def test_modes_and_no_template_ports(self):
        assert EVAL_TEMPLATE["input_mode"] == "dynamic"
        assert EVAL_TEMPLATE["output_mode"] == "dynamic"
        assert EVAL_TEMPLATE["input_definition"] == []
        assert EVAL_TEMPLATE["output_definition"] == []

    def test_config_schema_is_frozen_shape(self):
        assert EVAL_TEMPLATE["config_schema"] == {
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

    def test_config_schema_is_valid_draft7(self):
        jsonschema.Draft7Validator.check_schema(EVAL_TEMPLATE["config_schema"])


@pytest.mark.django_db
class TestEvalConfigSchema:
    def test_partial_accepts_half_filled_entry(self, graph_version, eval_node_template):
        node = Node(
            graph_version=graph_version,
            node_template=eval_node_template,
            type=NodeType.ATOMIC,
            name="E",
            config={"evaluators": [{}]},
        )
        node._validate_config_schema(partial=True)
        with pytest.raises(ValidationError, match="Invalid config"):
            node._validate_config_schema(partial=False)

    def test_full_accepts_unknown_keys(self, graph_version, eval_node_template):
        node = Node(
            graph_version=graph_version,
            node_template=eval_node_template,
            type=NodeType.ATOMIC,
            name="E",
            config={
                "evaluators": [
                    {
                        "key": "a",
                        "eval_template_id": "x",
                        "name": "Free text",
                        "eval_group": "g",
                    }
                ]
            },
        )
        node._validate_config_schema(partial=False)

    def test_wrong_types_rejected_on_drafts(self, graph_version, eval_node_template):
        node = Node(
            graph_version=graph_version,
            node_template=eval_node_template,
            type=NodeType.ATOMIC,
            name="E",
            config={"evaluators": [{"key": 1}]},
        )
        with pytest.raises(ValidationError):
            node._validate_config_schema(partial=True)


@pytest.mark.django_db
class TestIsEvalNode:
    def test_true_for_eval_node(self, graph_version, eval_node_template):
        node = Node(
            graph_version=graph_version,
            node_template=eval_node_template,
            type=NodeType.ATOMIC,
            name="Eval",
            config={},
        )
        assert is_eval_node(node) is True

    def test_false_for_other_template(self, node):
        assert is_eval_node(node) is False

    def test_false_for_none(self):
        assert is_eval_node(None) is False

    def test_false_without_template(self, subgraph_node):
        assert is_eval_node(subgraph_node) is False

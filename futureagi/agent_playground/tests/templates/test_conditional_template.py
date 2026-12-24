"""Tests for the conditional (If/Else) template definition."""

import jsonschema
import pytest
from jsonschema import Draft7Validator

from agent_playground.management.commands.seed_node_templates import (
    seed_node_templates,
)
from agent_playground.models.node import _strip_required
from agent_playground.models.node_template import NodeTemplate
from agent_playground.templates import get_all_templates
from agent_playground.templates.conditional import (
    CONDITIONAL_TEMPLATE,
    CONDITIONAL_TEMPLATE_NAME,
)


@pytest.mark.unit
class TestConditionalTemplate:
    """Tests for the conditional template definition, schema, and seeding."""

    def test_registered(self):
        templates = get_all_templates()
        assert CONDITIONAL_TEMPLATE_NAME in templates
        defn = templates[CONDITIONAL_TEMPLATE_NAME]
        assert defn is CONDITIONAL_TEMPLATE
        assert defn["input_mode"] == "dynamic"
        assert defn["output_mode"] == "dynamic"
        assert defn["input_definition"] == []
        assert defn["output_definition"] == []

    def test_schema_is_valid_draft7(self, db):
        Draft7Validator.check_schema(CONDITIONAL_TEMPLATE["config_schema"])
        rest = {
            k: v for k, v in CONDITIONAL_TEMPLATE.items() if k not in ("name", "ui")
        }
        template = NodeTemplate(name=CONDITIONAL_TEMPLATE_NAME, **rest)
        template.clean()

    def test_schema_accepts_empty_and_draft_rows(self):
        schema = CONDITIONAL_TEMPLATE["config_schema"]
        jsonschema.validate(instance={}, schema=schema)
        jsonschema.validate(
            instance={
                "branches": [
                    {
                        "id": "if",
                        "conditions": [{"left": "", "operator": "", "right": None}],
                    }
                ]
            },
            schema=schema,
        )

    def test_schema_is_structural_only(self):
        # The schema freezes on first seed; limits and key rules live in conditions.py.
        def keys(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    yield key
                    yield from keys(value)
            elif isinstance(node, list):
                for value in node:
                    yield from keys(value)

        found = set(keys(CONDITIONAL_TEMPLATE["config_schema"]))
        assert not found & {"maxItems", "propertyNames", "enum", "pattern"}

    def test_schema_requires_branch_id(self):
        schema = CONDITIONAL_TEMPLATE["config_schema"]
        missing_id = {"branches": [{"label": "x"}]}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(instance=missing_id, schema=schema)

        # Draft validation strips `required`, so config_errors must enforce `id`.
        jsonschema.validate(instance=missing_id, schema=_strip_required(schema))

    def test_seed_creates_conditional(self, db):
        seed_node_templates(NodeTemplate, template_filter=CONDITIONAL_TEMPLATE_NAME)
        qs = NodeTemplate.no_workspace_objects.filter(name=CONDITIONAL_TEMPLATE_NAME)
        assert qs.count() == 1

"""Unit tests for starter prompt base template seeding and node template copy."""

from __future__ import annotations

import copy
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_playground.templates.llm_prompt import LLM_PROMPT_TEMPLATE
from model_hub.apps import _seed_prompt_labels_after_migrate
from model_hub.models.prompt_base_template import (
    DEFAULT_SAMPLE_PROMPT_TEMPLATES,
    PromptBaseTemplate,
)
from model_hub.views.prompt_base_template import distinct_category_names


class _InMemoryTemplateManager:
    """Minimal stand-in for PromptBaseTemplate.no_workspace_objects."""

    def __init__(self):
        self.rows: list[SimpleNamespace] = []

    def filter(self, **kwargs):
        matches = [row for row in self.rows if self._matches(row, kwargs)]
        qs = MagicMock()
        qs.first.return_value = matches[0] if matches else None
        return qs

    def create(self, **kwargs):
        row = SimpleNamespace(deleted=False, **kwargs)
        self.rows.append(row)
        return row

    @staticmethod
    def _matches(row: SimpleNamespace, kwargs: dict) -> bool:
        for key, value in kwargs.items():
            if key.endswith("__isnull"):
                field = key[: -len("__isnull")]
                is_null = getattr(row, field, None) is None
                if is_null != value:
                    return False
            elif getattr(row, key, None) != value:
                return False
        return True


def test_default_sample_prompt_templates_have_valid_snapshots():
    assert len(DEFAULT_SAMPLE_PROMPT_TEMPLATES) == 20
    names = [spec["name"] for spec in DEFAULT_SAMPLE_PROMPT_TEMPLATES]
    assert len(names) == len(set(names))

    for spec in DEFAULT_SAMPLE_PROMPT_TEMPLATES:
        assert spec["name"].strip()
        assert spec["category"].strip()
        snapshot = spec["prompt_config_snapshot"]
        assert isinstance(snapshot, dict)
        messages = snapshot.get("messages")
        assert isinstance(messages, list) and len(messages) >= 2
        assert all(m.get("role") and m.get("content") for m in messages)
        configuration = snapshot.get("configuration")
        assert isinstance(configuration, dict)
        assert configuration.get("model_detail", {}).get("type") == "llm"
        assert configuration.get("output_format") in {"string", "json_object"}


def test_create_default_sample_templates_is_idempotent_and_restores_context(
    monkeypatch,
):
    manager = _InMemoryTemplateManager()
    monkeypatch.setattr(PromptBaseTemplate, "no_workspace_objects", manager)

    sentinel_ws = object()
    sentinel_org = object()
    sentinel_user = object()
    restored: list[dict] = []

    with (
        patch(
            "tfc.middleware.workspace_context.get_current_workspace",
            return_value=sentinel_ws,
        ),
        patch(
            "tfc.middleware.workspace_context.get_current_organization",
            return_value=sentinel_org,
        ),
        patch(
            "tfc.middleware.workspace_context.get_current_user",
            return_value=sentinel_user,
        ),
        patch(
            "tfc.middleware.workspace_context.no_workspace_access_bound",
            return_value=False,
        ),
        patch("tfc.middleware.workspace_context.clear_workspace_context") as clear_ctx,
        patch(
            "tfc.middleware.workspace_context.set_workspace_context",
            side_effect=lambda **kw: restored.append(kw),
        ),
    ):
        first = PromptBaseTemplate.create_default_sample_templates()
        second = PromptBaseTemplate.create_default_sample_templates()

    assert len(first) == len(DEFAULT_SAMPLE_PROMPT_TEMPLATES)
    assert second == []
    assert len(manager.rows) == len(DEFAULT_SAMPLE_PROMPT_TEMPLATES)
    for row in manager.rows:
        assert row.is_sample is True
        assert row.organization is None
        assert row.workspace is None
        assert row.created_by is None

    assert clear_ctx.call_count == 2
    assert len(restored) == 2
    assert restored[-1] == {
        "workspace": sentinel_ws,
        "organization": sentinel_org,
        "user": sentinel_user,
        "no_workspace_access": False,
    }


def test_post_migrate_hook_seeds_both_labels_and_sample_templates():
    fake_label = SimpleNamespace(name="Production")
    fake_template = SimpleNamespace(name="Code Review Assistant")

    with (
        patch(
            "model_hub.models.prompt_label.PromptLabel.create_default_system_labels",
            return_value=[fake_label],
        ) as seed_labels,
        patch(
            "model_hub.models.prompt_base_template.PromptBaseTemplate.create_default_sample_templates",
            return_value=[fake_template],
        ) as seed_templates,
    ):
        _seed_prompt_labels_after_migrate(sender=None)

    seed_labels.assert_called_once_with()
    seed_templates.assert_called_once_with()


def test_post_migrate_hook_isolates_label_seed_failure_from_template_seed():
    with (
        patch(
            "model_hub.models.prompt_label.PromptLabel.create_default_system_labels",
            side_effect=RuntimeError("db error"),
        ),
        patch(
            "model_hub.models.prompt_base_template.PromptBaseTemplate.create_default_sample_templates",
            return_value=[],
        ) as seed_templates,
    ):
        _seed_prompt_labels_after_migrate(sender=None)

    seed_templates.assert_called_once_with()


@pytest.mark.parametrize("internal_name", ["PromptVersion", "PromptTemplateNode"])
def test_llm_prompt_node_template_description_hides_internal_class_names(internal_name):
    description = LLM_PROMPT_TEMPLATE["description"]
    assert description.strip()
    assert internal_name not in description


@pytest.mark.parametrize(
    "spec", DEFAULT_SAMPLE_PROMPT_TEMPLATES, ids=lambda spec: spec["name"]
)
def test_default_template_is_complete(spec):
    snapshot = spec["prompt_config_snapshot"]
    system, user = (m["content"][0]["text"] for m in snapshot["messages"])
    assert [m["role"] for m in snapshot["messages"]] == ["system", "user"]
    assert "## Output format" in system or "## Final answer" in system
    assert "## Guardrails" in system or "## Safety" in system
    # Every opening pair of braces is a well-formed variable of the user message.
    assert "{{" not in system and "}}" not in system
    variables = re.findall(r"\{\{[a-z_]+\}\}", user)
    assert variables
    assert len(variables) == user.count("{{") == user.count("}}")
    configuration = snapshot["configuration"]
    assert isinstance(configuration["temperature"], float)
    # A provider's JSON mode refuses a request that never says "JSON".
    if configuration["output_format"] == "json_object":
        assert "JSON" in system


@pytest.mark.django_db
def test_seeding_updates_an_outdated_sample_and_no_user_template(
    organization, workspace, user
):
    spec = DEFAULT_SAMPLE_PROMPT_TEMPLATES[0]
    old_snapshot = {"messages": [{"role": "user", "content": "old"}]}
    PromptBaseTemplate.create_default_sample_templates()
    samples = PromptBaseTemplate.no_workspace_objects.filter(
        name=spec["name"], organization__isnull=True, is_sample=True
    )
    sample_id = samples.get().pk
    samples.update(
        category="writing", prompt_config_snapshot=copy.deepcopy(old_snapshot)
    )
    own = PromptBaseTemplate.no_workspace_objects.create(
        name=spec["name"],
        organization=organization,
        workspace=workspace,
        created_by=user,
        category="writing",
        prompt_config_snapshot=copy.deepcopy(old_snapshot),
    )

    assert PromptBaseTemplate.create_default_sample_templates() == []

    sample = samples.get()
    assert sample.pk == sample_id
    assert sample.category == spec["category"]
    assert sample.prompt_config_snapshot == spec["prompt_config_snapshot"]
    own.refresh_from_db()
    assert own.category == "writing"
    assert own.prompt_config_snapshot == old_snapshot

    with patch.object(PromptBaseTemplate, "save") as save:
        assert PromptBaseTemplate.create_default_sample_templates() == []
    save.assert_not_called()


@pytest.mark.parametrize(
    ("categories", "expected"),
    [
        (["support", "Support", None, "", "  "], ["Support"]),
        (["Support", "support", "SUPPORT"], ["Support"]),
        (["RAG & QA", "rag & qa"], ["RAG & QA"]),
        (["legacy", "zeta", "Alpha"], ["Alpha", "legacy", "zeta"]),
        (["my team", "MY TEAM", "My team"], ["My team"]),
        ([], []),
    ],
)
def test_distinct_category_names(categories, expected):
    assert distinct_category_names(categories) == expected

"""Unit tests for starter prompt base template seeding and node template copy."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_playground.templates.llm_prompt import LLM_PROMPT_TEMPLATE
from model_hub.apps import _seed_prompt_labels_after_migrate
from model_hub.models.prompt_base_template import (
    DEFAULT_SAMPLE_PROMPT_TEMPLATES,
    PromptBaseTemplate,
)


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
    assert len(DEFAULT_SAMPLE_PROMPT_TEMPLATES) >= 4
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

"""Regression tests for workspace-scoped custom model resolution in run_prompt."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentic_eval.core_evals.run_prompt.litellm_models import (
    resolve_scoped_custom_model,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.factory import (
    ModelHandlerFactory,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.custom_model_handler import (
    CustomModelHandler,
)


def test_resolve_scoped_custom_model_blocks_sibling_workspace(monkeypatch):
    """A custom model saved in workspace B must not resolve for workspace A or None."""
    ws_b_model = SimpleNamespace(
        workspace_id="ws-b",
        organization_id="org-1",
        user_model_id="private-chat-b",
        provider="custom",
        actual_json={"endpoint_url": "https://b.invalid/v1", "headers": {"X-Key": "b"}},
    )
    legacy_model = SimpleNamespace(
        workspace_id=None,
        organization_id="org-1",
        user_model_id="legacy-shared",
        provider="custom",
        actual_json={"endpoint_url": "https://legacy.invalid/v1", "headers": {}},
    )

    def _fake_filter(scope, *, organization_id, user_model_id, deleted):
        # Simulate SQL evaluation of Q(workspace_id=ws) | Q(workspace__isnull=True)
        scope_str = str(scope)
        rows = []
        for candidate in (ws_b_model, legacy_model):
            if (
                candidate.organization_id != organization_id
                or candidate.user_model_id != user_model_id
            ):
                continue
            if candidate.workspace_id is None:
                rows.append(candidate)
            elif f"('workspace_id', '{candidate.workspace_id}')" in scope_str:
                rows.append(candidate)
        return rows

    fake_manager = MagicMock()
    fake_manager.filter.side_effect = _fake_filter
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.no_workspace_objects",
        fake_manager,
    )

    assert (
        resolve_scoped_custom_model("org-1", "private-chat-b", workspace_id="ws-b")
        is ws_b_model
    )
    assert (
        resolve_scoped_custom_model("org-1", "private-chat-b", workspace_id="ws-a")
        is None
    )
    monkeypatch.setattr(
        "tfc.middleware.workspace_context.get_current_workspace",
        lambda: SimpleNamespace(id="ws-a"),
    )
    assert (
        resolve_scoped_custom_model("org-1", "private-chat-b", workspace_id=None)
        is None
    )
    assert (
        resolve_scoped_custom_model("org-1", "legacy-shared", workspace_id="ws-a")
        is legacy_model
    )


def test_factory_and_custom_model_handler_enforce_workspace_scope(monkeypatch):
    """ModelHandlerFactory._is_custom_model and CustomModelHandler refuse sibling models."""
    ws_b_model = SimpleNamespace(
        workspace_id="ws-b",
        organization_id="org-1",
        user_model_id="private-chat-b",
        provider="custom",
        actual_json={"endpoint_url": "https://b.invalid/v1", "headers": {"X-Key": "b"}},
        input_token_cost=0.0,
        output_token_cost=0.0,
    )

    def _fake_resolve(org_id, model_name, workspace_id=None):
        if (
            org_id == "org-1"
            and model_name == "private-chat-b"
            and workspace_id == "ws-b"
        ):
            return ws_b_model
        return None

    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.litellm_models.resolve_scoped_custom_model",
        _fake_resolve,
    )

    assert (
        ModelHandlerFactory._is_custom_model("private-chat-b", "org-1", "ws-b") is True
    )
    assert (
        ModelHandlerFactory._is_custom_model("private-chat-b", "org-1", "ws-a") is False
    )
    assert (
        ModelHandlerFactory._is_custom_model("private-chat-b", "org-1", None) is False
    )

    handler_a = CustomModelHandler.__new__(CustomModelHandler)
    handler_a.context = SimpleNamespace(
        organization_id="org-1", workspace_id="ws-a", model="private-chat-b"
    )
    with pytest.raises(ValueError, match="not found"):
        handler_a._load_custom_model_config()

    handler_b = CustomModelHandler.__new__(CustomModelHandler)
    handler_b.context = SimpleNamespace(
        organization_id="org-1", workspace_id="ws-b", model="private-chat-b"
    )
    handler_b._load_custom_model_config()
    assert handler_b._custom_model_config["endpoint_url"] == "https://b.invalid/v1"

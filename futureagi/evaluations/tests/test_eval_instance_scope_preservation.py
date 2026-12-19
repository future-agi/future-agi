"""Tests that create_eval_instance preserves the run's authorized tenant scope."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from evaluations.engine.instance import create_eval_instance


class _CapturingEval:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def test_agent_evaluator_function_eval_config_cannot_override_run_scope():
    """A template's function_eval config must not replace organization_id or workspace_id."""
    nested_cfg = {
        "organization_id": "other-org",
        "workspace_id": "other-ws",
        "user_id": "forged-user",
        "extra_param": "kept",
    }
    template = SimpleNamespace(
        id="tpl-1",
        name="agent-fn-eval",
        config={
            "eval_type_id": "AgentEvaluator",
            "function_eval": True,
            "rule_prompt": "check output",
            "model": "turing_large",
            "config": nested_cfg,
        },
        organization=None,
        organization_id=None,
        workspace=None,
        workspace_id=None,
        choices=[],
        choice_scores=None,
        pass_threshold=0.5,
        multi_choice=False,
        criteria=None,
    )

    with (
        patch(
            "accounts.models.organization.Organization.objects.filter"
        ) as mock_org_filter,
        patch(
            "evaluations.engine.instance._default_workspace_id",
            return_value="ws-run",
        ),
    ):
        mock_org_filter.return_value.first.return_value = MagicMock(id="org-run")
        instance, _ = create_eval_instance(
            _CapturingEval,
            template,
            config={},
            model="turing_large",
            organization_id="org-run",
            workspace_id="ws-run",
            actor_user_id="user-run",
            use_working_copy=True,
        )

    assert instance.kwargs["organization_id"] == "org-run"
    assert instance.kwargs["workspace_id"] == "ws-run"
    assert instance.kwargs["user_id"] == "user-run"
    assert instance.kwargs["extra_param"] == "kept"
    # Template dict was copied rather than mutated in place.
    assert nested_cfg["organization_id"] == "other-org"
    assert nested_cfg["workspace_id"] == "other-ws"


def test_custom_prompt_evaluator_function_eval_config_strips_injected_tenant_scope():
    """A Turing CustomPromptEvaluator with function_eval config strips injected org/workspace."""
    nested_cfg = {
        "organization_id": "other-org",
        "workspace_id": "other-ws",
        "user_id": "forged-user",
        "rule_prompt": "check",
    }
    template = SimpleNamespace(
        id="tpl-2",
        name="custom-fn-eval",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "function_eval": True,
            "rule_prompt": "check",
            "model": "turing_large",
            "config": nested_cfg,
        },
        organization=None,
        organization_id=None,
        workspace=None,
        workspace_id=None,
        choices=[],
        choice_scores=None,
        pass_threshold=0.5,
        multi_choice=False,
        criteria=None,
    )

    with patch(
        "accounts.models.organization.Organization.objects.filter"
    ) as mock_org_filter:
        mock_org_filter.return_value.first.return_value = MagicMock(id="org-run")
        instance, _ = create_eval_instance(
            _CapturingEval,
            template,
            config={},
            model="turing_large",
            organization_id="org-run",
            workspace_id="ws-run",
            use_working_copy=True,
        )

    assert "organization_id" not in instance.kwargs
    assert "workspace_id" not in instance.kwargs
    assert "user_id" not in instance.kwargs

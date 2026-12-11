"""Unpatched credential-path tests for eval judge BYOK lookup and experiment scoring."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentic_eval.core.llm.provider_keys import (
    ProviderKeyMissingError,
    required_provider_key,
)
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from evaluations.engine.instance import create_eval_instance
from integrations.services.credentials import CredentialManager
from model_hub.models.choices import OwnerChoices


class _InMemoryCredQuerySet(list):
    def filter(self, **kwargs):
        out = []
        for row in self:
            matched = True
            for k, v in kwargs.items():
                if k == "workspace_id__isnull":
                    is_null = getattr(row, "workspace_id", None) is None
                    if is_null != bool(v):
                        matched = False
                elif k.endswith("__iexact"):
                    field = k[: -len("__iexact")]
                    if str(getattr(row, field, "") or "").lower() != str(v).lower():
                        matched = False
                else:
                    actual = getattr(row, k, None)
                    if actual != v and str(actual) != str(v):
                        matched = False
            if matched:
                out.append(row)
        return _InMemoryCredQuerySet(out)

    def first(self):
        return self[0] if self else None


def _gateway_cred_row(org_id, provider_name: str, api_key: str, workspace_id=None):
    encrypted = CredentialManager().encrypt({"api_key": api_key})
    return SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=workspace_id,
        provider_name=provider_name,
        encrypted_credentials=encrypted,
        extra_config={},
        base_url="",
        is_active=True,
        deleted=False,
    )


def _model_hub_key_row(org_id, provider: str, api_key: str, workspace_id=None):
    return SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=workspace_id,
        provider=provider,
        actual_key=api_key,
        key=api_key,
        actual_json=None,
        deleted=False,
    )


def test_openrouter_gateway_byok_key_resolves_for_eval_judge_unpatched(monkeypatch):
    """Exercises real CredentialManager decrypt -> gateway_provider_keys ->
    provider_keys / LiteLLMModelManager / create_eval_instance without patching
    any lookup helpers."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    org_id = uuid4()
    ws_id = uuid4()
    test_secret = "openrouter-byok-test-credential-alpha"
    gw_rows = _InMemoryCredQuerySet(
        [_gateway_cred_row(org_id, "openrouter", test_secret)]
    )
    empty_api_keys = _InMemoryCredQuerySet([])

    with (
        patch(
            "accounts.models.organization.Organization.objects.filter",
            return_value=_InMemoryCredQuerySet([SimpleNamespace(id=org_id)]),
        ),
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            side_effect=lambda **kw: gw_rows.filter(**kw),
        ),
        patch(
            "model_hub.models.api_key.ApiKey.no_workspace_objects.filter",
            side_effect=lambda **kw: empty_api_keys.filter(**kw),
        ),
        patch(
            "model_hub.services.gateway_provider_keys._workspace_allowed_for_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
            side_effect=__import__(
                "model_hub.models.custom_models", fromlist=["CustomAIModel"]
            ).CustomAIModel.DoesNotExist,
        ),
        patch.object(LiteLLMModelManager, "_find_api_key_entry", return_value=None),
    ):
        # 1. Direct provider_keys lookup resolves encrypted gateway credential.
        resolved = required_provider_key(
            "openrouter",
            None,
            "OPENROUTER_API_KEY",
            organization_id=org_id,
            workspace_id=ws_id,
        )
        assert resolved == test_secret

        # 2. LiteLLMModelManager falls back to AI Gateway BYOK credential.
        mgr = LiteLLMModelManager("openrouter/openai/gpt-4o-mini")
        assert (
            mgr.get_api_key(organization_id=org_id, workspace_id=ws_id) == test_secret
        )
        assert mgr.credential_provider == "openrouter"

        # 3. create_eval_instance resets stale template provider and binds org_id.
        template = SimpleNamespace(
            id=uuid4(),
            name="judge-openrouter-gateway-test",
            owner=OwnerChoices.USER.value,
            organization=SimpleNamespace(id=org_id),
            workspace=SimpleNamespace(id=ws_id),
            workspace_id=ws_id,
            choices=None,
            multi_choice=False,
            choice_scores=None,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "provider": "openai",
                "model": "gpt-4o-mini",
                "rule_prompt": "Answer whether {{output}} answers {{input}}.",
                "output": "Pass/Fail",
                "required_keys": ["input", "output"],
            },
        )
        evaluator, _ = create_eval_instance(
            CustomPromptEvaluator,
            template,
            model="openrouter/openai/gpt-4o-mini",
            organization_id=str(org_id),
            workspace_id=str(ws_id),
        )
        assert evaluator.provider == "openrouter"
        assert evaluator.api_key == test_secret
        assert evaluator.llm_client is not None
        assert evaluator.org_id == str(org_id)


def test_openrouter_model_hub_key_and_binding_model_override_resolve(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    org_id = uuid4()
    ws_id = uuid4()
    test_secret = "openrouter-modelhub-test-credential-beta"
    api_key_row = _model_hub_key_row(org_id, "openrouter", test_secret)
    empty_gw = _InMemoryCredQuerySet([])
    mh_rows = _InMemoryCredQuerySet([api_key_row])

    with (
        patch(
            "accounts.models.organization.Organization.objects.filter",
            return_value=_InMemoryCredQuerySet([SimpleNamespace(id=org_id)]),
        ),
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            side_effect=lambda **kw: empty_gw.filter(**kw),
        ),
        patch(
            "model_hub.models.api_key.ApiKey.no_workspace_objects.filter",
            side_effect=lambda **kw: mh_rows.filter(**kw),
        ),
        patch(
            "model_hub.services.gateway_provider_keys._workspace_allowed_for_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
            side_effect=__import__(
                "model_hub.models.custom_models", fromlist=["CustomAIModel"]
            ).CustomAIModel.DoesNotExist,
        ),
        patch.object(
            LiteLLMModelManager, "_find_api_key_entry", return_value=api_key_row
        ),
    ):
        resolved = required_provider_key(
            "openrouter",
            None,
            "OPENROUTER_API_KEY",
            organization_id=org_id,
            workspace_id=ws_id,
        )
        assert resolved == test_secret

        template = SimpleNamespace(
            id=uuid4(),
            name="judge-openrouter-binding-test",
            owner=OwnerChoices.USER.value,
            organization=SimpleNamespace(id=org_id),
            workspace=SimpleNamespace(id=ws_id),
            workspace_id=ws_id,
            choices=None,
            multi_choice=False,
            choice_scores=None,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "model": "turing_large",
                "rule_prompt": "Check {{output}}.",
                "output": "Pass/Fail",
                "required_keys": ["output"],
            },
        )
        # Binding run_config.model override must apply before prepare_eval_config.
        evaluator, _ = create_eval_instance(
            CustomPromptEvaluator,
            template,
            runtime_config={"run_config": {"model": "openrouter/openai/gpt-4o-mini"}},
            organization_id=str(org_id),
            workspace_id=str(ws_id),
        )
        assert evaluator.model_name == "openrouter/openai/gpt-4o-mini"
        assert evaluator.provider == "openrouter"
        assert evaluator.api_key == test_secret


def test_missing_provider_key_raises_typed_error(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    empty = _InMemoryCredQuerySet([])
    with (
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            return_value=empty,
        ),
        patch(
            "model_hub.models.api_key.ApiKey.no_workspace_objects.filter",
            return_value=empty,
        ),
    ):
        with pytest.raises(ProviderKeyMissingError) as exc_info:
            required_provider_key(
                "openrouter",
                None,
                "OPENROUTER_API_KEY",
                organization_id=uuid4(),
            )
    assert exc_info.value.provider == "openrouter"


def test_deterministic_levenshtein_eval_scores_without_api_keys(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    from agentic_eval.core_evals.fi_evals.function.wrapper import (
        LevenshteinSimilarity,
    )

    template = SimpleNamespace(
        id=uuid4(),
        name="levenshtein-no-key-test",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
        choice_scores=None,
        config={
            "eval_type_id": "LevenshteinSimilarity",
            "function_eval": True,
            "required_keys": ["output", "expected"],
            "output": "score",
        },
    )
    evaluator, _ = create_eval_instance(LevenshteinSimilarity, template)
    result = evaluator.run(output="hello world", expected="hello world")
    assert result is not None
    first = result.eval_results[0]
    assert first["failure"] is False
    assert float(first["metrics"][0]["value"]) == pytest.approx(1.0)

"""DB-backed eval judge key lookup: nothing is patched.

A provider key saved for an organization in the AI Gateway is a real
``AgentccProviderCredential`` row with Fernet-encrypted credentials. The judge
must find it through the real ORM, decryption and workspace checks, as an eval
worker does: no ambient workspace context, org and workspace ids passed in.
The older tests in test_eval_judge_byok_lookup.py replace the credential
queryset, so they cannot catch a broken query or scope rule.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.models.provider_credential import AgentccProviderCredential
from agentic_eval.core.llm.provider_keys import (
    ProviderKeyMissingError,
    optional_provider_key,
    required_provider_key,
)
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from evaluations.engine.instance import create_eval_instance
from integrations.services.credentials import CredentialManager
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import OwnerChoices
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db

ORG_SECRET = "openrouter-db-judge-key-org-level"
WS_SECRET = "openrouter-db-judge-key-workspace"


@pytest.fixture(autouse=True)
def _no_platform_keys(monkeypatch):
    for var in ("OPENROUTER_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    yield
    clear_workspace_context()


def _save_gateway_key(organization, provider, api_key, workspace=None):
    """Save a key the way the AI Gateway providers view does, then return it."""
    clear_workspace_context()
    cred = AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider_name=provider,
        display_name=provider,
        encrypted_credentials=CredentialManager.encrypt({"api_key": api_key}),
        api_format="openai",
        models_list=[],
        is_active=True,
    )
    cred.refresh_from_db()
    assert cred.workspace_id == (workspace.id if workspace else None)
    return cred


def _workspace(organization, name, *, is_default=False):
    return Workspace.objects.create(
        name=name,
        display_name=name,
        organization=organization,
        is_default=is_default,
        is_active=True,
    )


def test_org_level_gateway_key_resolves_for_judge_from_db():
    org = Organization.objects.create(name="Judge Key Org")
    ws = _workspace(org, "Default Workspace", is_default=True)
    _save_gateway_key(org, "openrouter", ORG_SECRET)
    clear_workspace_context()

    assert (
        required_provider_key(
            "openrouter", None, "OPENROUTER_API_KEY", organization_id=org.id
        )
        == ORG_SECRET
    )
    # An org-level key also serves every workspace of the organization.
    assert (
        required_provider_key(
            "openrouter",
            None,
            "OPENROUTER_API_KEY",
            organization_id=org.id,
            workspace_id=ws.id,
        )
        == ORG_SECRET
    )


def test_workspace_saved_gateway_key_resolves_only_in_its_workspace():
    org = Organization.objects.create(name="Judge Key Workspace Org")
    ws = _workspace(org, "Default Workspace", is_default=True)
    other_ws = _workspace(org, "Other Workspace")
    _save_gateway_key(org, "openrouter", WS_SECRET, workspace=ws)
    clear_workspace_context()

    assert (
        required_provider_key(
            "openrouter",
            None,
            "OPENROUTER_API_KEY",
            organization_id=org.id,
            workspace_id=ws.id,
        )
        == WS_SECRET
    )
    assert (
        optional_provider_key(
            None,
            "OPENROUTER_API_KEY",
            provider="openrouter",
            organization_id=org.id,
            workspace_id=other_ws.id,
        )
        is None
    )


def test_saved_gateway_key_never_crosses_organizations():
    org = Organization.objects.create(name="Judge Key Owner Org")
    other_org = Organization.objects.create(name="Judge Key Other Org")
    other_ws = _workspace(other_org, "Default Workspace", is_default=True)
    _save_gateway_key(org, "openrouter", ORG_SECRET)
    clear_workspace_context()

    with pytest.raises(ProviderKeyMissingError):
        required_provider_key(
            "openrouter",
            None,
            "OPENROUTER_API_KEY",
            organization_id=other_org.id,
            workspace_id=other_ws.id,
        )
    # A workspace of another organization is refused even with the owner's org id.
    assert (
        optional_provider_key(
            None,
            "OPENROUTER_API_KEY",
            provider="openrouter",
            organization_id=org.id,
            workspace_id=other_ws.id,
        )
        is None
    )


def test_gateway_listing_hides_nothing_where_the_organization_key_is_used():
    """An organization-wide key serves every workspace, so a gateway provider's
    listing must not replace that key's models in any of them."""
    org = Organization.objects.create(name="Proxy Listing Org")
    _workspace(org, "Default Workspace", is_default=True)
    other_ws = _workspace(org, "Other Workspace")
    cred = _save_gateway_key(org, "openai", "synthetic-proxy-key")
    AgentccProviderCredential.no_workspace_objects.filter(pk=cred.pk).update(
        extra_config={
            "discovered_models": ["gpt-4o-mini", "gpt-only-on-proxy"],
            "models_catalog_authoritative": True,
        }
    )

    def model_names(workspace_id):
        manager = LiteLLMModelManager(
            "", organization_id=org.id, workspace_id=workspace_id
        )
        return {model["model_name"] for model in manager.models}

    set_workspace_context(workspace=other_ws, organization=org)
    # Without a key of the organization's own, the listing is the catalog.
    names = model_names(other_ws.id)
    assert "gpt-only-on-proxy" in names and "gpt-4o" not in names

    clear_workspace_context()
    key = ApiKey.objects.create(
        organization=org, provider="openai", key="synthetic-org-key"
    )
    key.refresh_from_db()
    assert key.workspace_id is None

    set_workspace_context(workspace=other_ws, organization=org)
    # Some callers name only the organization.
    for workspace_id in (other_ws.id, None):
        names = model_names(workspace_id)
        assert "gpt-4o" in names
        assert "gpt-only-on-proxy" not in names


def test_eval_judge_instance_binds_saved_gateway_key_from_db():
    org = Organization.objects.create(name="Judge Instance Org")
    ws = _workspace(org, "Default Workspace", is_default=True)
    _save_gateway_key(org, "openrouter", WS_SECRET, workspace=ws)
    clear_workspace_context()

    mgr = LiteLLMModelManager("openrouter/openai/gpt-4o-mini")
    assert mgr.get_api_key(organization_id=org.id, workspace_id=ws.id) == WS_SECRET
    assert mgr.credential_provider == "openrouter"

    template = SimpleNamespace(
        id=uuid4(),
        name="judge-openrouter-db-test",
        owner=OwnerChoices.USER.value,
        organization=org,
        workspace=ws,
        workspace_id=ws.id,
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
        organization_id=str(org.id),
        workspace_id=str(ws.id),
    )
    assert evaluator.provider == "openrouter"
    assert evaluator.api_key == WS_SECRET
    assert evaluator.llm_client is not None

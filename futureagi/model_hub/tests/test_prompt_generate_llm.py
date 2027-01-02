"""Unit tests for prompt generation / improvement LLM resolution."""

import asyncio
import json
import re
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.conf import settings
from django.utils import timezone

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from ee.agenthub.prompt_generate_agent.prompt_generate import (
    PromptGenerator,
    PromptSuggestionGenerator,
)
from model_hub.models.api_key import ApiKey
from model_hub.utils import (
    async_generate_prompt_runner,
    async_improve_prompt_runner,
    direct_prompt_settlement,
)
from model_hub.utils.direct_prompt_settlement import PROVIDER_REFUSED_MESSAGE
from model_hub.utils.prompt_generate_llm import (
    DEFAULT_PLATFORM_MODEL,
    DEFAULT_PLATFORM_PROVIDER,
    MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE,
    PromptGenerateCredentialsError,
    _has_platform_gateway,
    _lookup_org_byok_key,
    _utcnow,
    configure_prompt_generator_llm,
    resolve_prompt_generate_llm_config,
)
from model_hub.utils.websocket_direct_manager import WebSocketDirectManager
from sockets.direct_prompt_job import DirectPromptJob
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    workspace_context,
)


def _clear_provider_env(monkeypatch):
    monkeypatch.delattr(settings, "AGENTCC_INTERNAL_API_KEY", raising=False)
    monkeypatch.setattr(settings, "EE_LICENSE_KEY", "", raising=False)
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: False
    )
    for var in (
        "AGENTCC_INTERNAL_API_KEY",
        "EE_LICENSE_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "PROMPT_GENERATE_MODEL",
        "PROMPT_GENERATE_PROVIDER",
        "BEDROCK_SONNET_ARN",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GORQ_API_KEY",
        "GROQ_API_KEY",
        "XAI_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def _use_cloud_gateway(monkeypatch):
    """FutureAGI Cloud with its internal gateway and no other credentials."""
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: True
    )
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")


def _use_self_hosted_install(monkeypatch):
    """A fresh self-hosted install: every installer sets the local gateway key."""
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-local-test-key")


_SERVICE_ACCOUNT = {
    "type": "service_account",
    "client_email": "prompts@self-hosted-project.iam.gserviceaccount.com",
    "private_key": "synthetic-private-key",
    "token_uri": "https://oauth2.googleapis.com/token",
}
_AUTHORIZED_USER = {
    "type": "authorized_user",
    "client_id": "synthetic-client-id",
    "client_secret": "synthetic-client-secret",
    "refresh_token": "synthetic-refresh-token",
}
# One complete credentials file of each supported kind.
_GOOGLE_CREDENTIALS = (
    _SERVICE_ACCOUNT,
    _AUTHORIZED_USER,
    {
        "type": "external_account",
        "audience": "//iam.googleapis.com/projects/1/locations/global/pool",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "token_url": "https://sts.googleapis.com/v1/token",
        "credential_source": {"file": "/var/run/token"},
    },
    {
        **_AUTHORIZED_USER,
        "type": "external_account_authorized_user",
        "token_url": "https://sts.googleapis.com/v1/oauthtoken",
    },
    {
        "type": "impersonated_service_account",
        "service_account_impersonation_url": (
            "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
            "prompts@self-hosted-project.iam.gserviceaccount.com:generateAccessToken"
        ),
        "source_credentials": _AUTHORIZED_USER,
    },
)


def _external_account(source, **fields):
    """A complete external account file, apart from its ``credential_source``."""
    account = next(c for c in _GOOGLE_CREDENTIALS if c["type"] == "external_account")
    return {**account, "credential_source": source, **fields}


def _assert_shown_in_the_ui(message):
    """The rules of isShowableText in frontend/src/utils/safeMessage.js.

    The UI replaces a message that breaks one by "Something went wrong".
    """
    assert isinstance(message, str)
    assert 0 < len(message) <= 220  # the UI allows 240
    assert message.isascii()
    assert not re.search(r"[\r\n]", message)
    assert not re.search(
        r"DB::|ClickHouse|Stack\s*trace|Traceback|Code:\s*\d+|maximum:\s*\d+"
        r"|elapsed\s+\d+",
        message,
        re.IGNORECASE,
    )
    assert not re.search(r"\bSELECT\s|\bselect\s+\*", message)


def _use_vertex_file(monkeypatch, tmp_path, content):
    """Point the deployment at a Google credentials file with ``content``."""
    path = tmp_path / "vertex.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(path))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "self-hosted-project")


def test_prompt_generators_default_to_internal_gemini_3_8_flash(monkeypatch):
    _clear_provider_env(monkeypatch)
    assert PromptGenerator._config == ModelConfigs.VERTEX_GEMINI_3_8_FLASH
    assert PromptSuggestionGenerator._config == ModelConfigs.VERTEX_GEMINI_3_8_FLASH
    assert (
        ModelConfigs.VERTEX_GEMINI_3_8_FLASH.model_name == "vertex_ai/gemini-3.8-flash"
    )
    assert ModelConfigs.VERTEX_GEMINI_4_NEON.model_name == "vertex_ai/gemini-4-neon"
    assert ModelConfigs.VERTEX_GEMINI_4_NEON.vertex_location == "global"

    # Construction succeeds even without gateway or Vertex credentials so
    # configure_prompt_generator_llm() can attach a self-hosted fallback.
    gen = PromptGenerator()
    sug = PromptSuggestionGenerator()
    assert gen.llm is None
    assert sug.llm is None


def test_resolve_uses_platform_gemini_flash_on_internal_gateway(monkeypatch):
    _use_cloud_gateway(monkeypatch)
    # Even if a stale Bedrock ARN is present in env, hosted platform gateway
    # uses FutureAGI's internal Vertex Gemini Flash directly.
    monkeypatch.setenv(
        "BEDROCK_SONNET_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/stale",
    )

    resolved = resolve_prompt_generate_llm_config(
        default_model_name=DEFAULT_PLATFORM_MODEL,
        default_provider=DEFAULT_PLATFORM_PROVIDER,
        organization_id=str(uuid.uuid4()),
    )

    assert resolved.source == "platform_default"
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-3.8-flash"
    assert resolved.api_key is None


def test_resolve_supports_gemini_4_neon_via_env_override_on_platform_gateway(
    monkeypatch,
):
    _use_cloud_gateway(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "vertex_ai/gemini-4-neon")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-attach-on-gateway")

    resolved = resolve_prompt_generate_llm_config(organization_id=str(uuid.uuid4()))

    assert resolved.source == "env_override"
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-4-neon"
    assert resolved.api_key is None


def test_resolve_uses_explicit_env_override_on_self_hosted(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "openrouter/openai/gpt-4o-mini")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")

    resolved = resolve_prompt_generate_llm_config()

    assert resolved.source == "env_override"
    assert resolved.provider == "openrouter"
    assert resolved.model_name == "openrouter/openai/gpt-4o-mini"
    assert resolved.api_key == "or-test-key"


def test_resolve_uses_direct_vertex_creds_and_ignores_empty_or_malformed_json(
    monkeypatch, tmp_path
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "futureagiprimary")

    for bad_content in ("{}", "{ }", "not-json", "[]"):
        bad_creds = tmp_path / "bad.json"
        bad_creds.write_text(bad_content, encoding="utf-8")
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(bad_creds))
        with pytest.raises(PromptGenerateCredentialsError):
            resolve_prompt_generate_llm_config(default_model_name="")

    _use_vertex_file(monkeypatch, tmp_path, _SERVICE_ACCOUNT)

    resolved = resolve_prompt_generate_llm_config()
    assert resolved.source == "platform_default"
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-3.8-flash"
    assert resolved.api_key is None


def test_resolve_env_override_without_gateway_requires_matching_deployment_key(
    monkeypatch,
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "openrouter/openai/gpt-4o-mini")
    with pytest.raises(PromptGenerateCredentialsError, match="OPENROUTER_API_KEY"):
        resolve_prompt_generate_llm_config()

    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "vertex_ai/gemini-4-neon")
    with pytest.raises(
        PromptGenerateCredentialsError, match="GOOGLE_APPLICATION_CREDENTIALS"
    ):
        resolve_prompt_generate_llm_config()


def test_prompt_generators_construct_lazily_even_when_vertex_env_vars_are_set(
    monkeypatch, tmp_path
):
    """PromptGenerator / PromptSuggestionGenerator must not eagerly fail in __init__
    even if GOOGLE_APPLICATION_CREDENTIALS and GOOGLE_CLOUD_PROJECT are set."""
    _clear_provider_env(monkeypatch)
    creds = tmp_path / "placeholder.json"
    creds.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "futureagiprimary")

    gen = PromptGenerator()
    sug = PromptSuggestionGenerator()
    assert gen.llm is None
    assert sug.llm is None
    assert hasattr(gen, "organization_id")
    assert hasattr(sug, "organization_id")


def test_cloud_openai_and_openrouter_overrides_construct_and_use_gateway(monkeypatch):
    """Cloud overrides for OpenAI (no local key) and OpenRouter (with env key)
    both initialize cleanly and route through the internal gateway."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env-should-not-bypass-gw")

    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=MagicMock(),
        ),
    ):
        llm_openai: Any = LLM(
            provider="openai",
            model_name="gpt-5.1",
            api_key=None,
            org_id=None,
        )
        assert llm_openai.llm_client is None
        assert llm_openai._uses_caller_api_key() is False

        llm_openrouter: Any = LLM(
            provider="openrouter",
            model_name="openrouter/openai/gpt-4o-mini",
            api_key=None,
            org_id=None,
        )
        assert llm_openrouter._uses_caller_api_key() is False

        # Gateway-backed openrouter and xai without vendor keys must also construct cleanly.
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        monkeypatch.delenv("XAI_API_KEY", raising=False)
        llm_openrouter_keyless: Any = LLM(
            provider="openrouter",
            model_name="openrouter/openai/gpt-4o-mini",
            api_key=None,
            org_id=None,
        )
        llm_xai_keyless: Any = LLM(
            provider="xai",
            model_name="grok-3",
            api_key=None,
            org_id=None,
        )
        assert llm_openrouter_keyless.llm_client is None
        assert llm_xai_keyless.llm_client is None


def test_resolve_keeps_bedrock_fallback_on_self_hosted_without_gateway(monkeypatch):
    _clear_provider_env(monkeypatch)
    arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test"
    monkeypatch.setenv("BEDROCK_SONNET_ARN", arn)

    resolved = resolve_prompt_generate_llm_config()

    assert resolved.source == "bedrock_default"
    assert resolved.provider == "aws_bedrock_anthropic"
    assert resolved.model_name == arn
    assert resolved.api_key is None


@pytest.mark.django_db
def test_cloud_never_uses_customer_byok_keys(monkeypatch, organization, workspace):
    _use_cloud_gateway(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key="sk-customer-byok-key",
    )
    scope = {
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id),
    }
    generator = SimpleNamespace(
        _config=ModelConfigs.VERTEX_GEMINI_3_8_FLASH, llm=None, organization_id=None
    )

    with (
        patch(
            "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
            side_effect=AssertionError("Cloud must not read customer keys"),
        ),
        patch("agentic_eval.core.llm.llm.LLM") as mock_llm,
    ):
        resolved = configure_prompt_generator_llm(generator, **scope)
        monkeypatch.setenv("PROMPT_GENERATE_MODEL", "gpt-5.1")
        override = resolve_prompt_generate_llm_config(**scope)

    assert resolved.source == "platform_default"
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-3.8-flash"
    assert resolved.api_key is None
    assert mock_llm.call_args.kwargs["api_key"] is None
    assert mock_llm.call_args.kwargs["require_gateway"] is True
    assert (override.source, override.provider) == ("env_override", "openai")
    assert override.api_key is None


def test_self_hosted_local_gateway_key_is_not_the_platform_gateway(monkeypatch):
    from ee.usage.services.gateway_llm_client import _resolve_gateway_config

    _use_self_hosted_install(monkeypatch)

    # The gateway client alone cannot tell this install from Cloud.
    assert _resolve_gateway_config()[1:] == ("gw-local-test-key", "cloud")
    assert _has_platform_gateway() is False


@pytest.mark.django_db
@pytest.mark.parametrize("saved_in", ["workspace", "organization", "gateway"])
def test_self_hosted_uses_the_saved_provider_key(
    saved_in, monkeypatch, organization, workspace
):
    from agentcc.models.provider_credential import AgentccProviderCredential
    from agentic_eval.core.llm.llm import LLM
    from integrations.services.credentials import CredentialManager

    _use_self_hosted_install(monkeypatch)
    # A saved key goes before a deployment key, also of an earlier provider.
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env")
    if saved_in == "gateway":
        AgentccProviderCredential.no_workspace_objects.create(
            organization=organization,
            provider_name="openai",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "sk-org-openai"}
            ),
            base_url="https://api.openai.com",
            extra_config={},
            models_list=[],
        )
    else:
        ApiKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace if saved_in == "workspace" else None,
            provider="openai",
            key="sk-org-openai",
        )

    generator = PromptGenerator()
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ) as gateway,
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=MagicMock(),
        ),
    ):
        resolved = configure_prompt_generator_llm(
            generator,
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )

    assert resolved.source == "org_byok_fallback"
    assert resolved.provider == "openai"
    assert resolved.model_name == "gpt-4o-mini"
    assert resolved.api_key == "sk-org-openai"
    assert resolved.max_tokens == 8100
    llm: Any = generator.llm
    assert isinstance(llm, LLM)
    assert llm.api_key == "sk-org-openai"
    gateway.assert_called_once()
    assert llm._gateway_client is None
    assert llm._async_gateway_client is None


@pytest.mark.django_db
def test_org_key_the_provider_rejected_is_skipped_until_it_works_again(
    organization, workspace
):
    row = ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key="sk-customer-saved",
        auth_failed_at=timezone.now(),
    )
    scope = {"organization_id": organization.id, "workspace_id": workspace.id}

    assert _lookup_org_byok_key("openai", **scope) is None

    ApiKey.no_workspace_objects.filter(pk=row.pk).update(auth_failed_at=None)
    assert _lookup_org_byok_key("openai", **scope) == "sk-customer-saved"


def _save_key(store, organization, workspace, key, provider="openai"):
    """Save ``key`` in ``workspace``, or for the whole organization when None."""
    from agentcc.models.provider_credential import AgentccProviderCredential
    from integrations.services.credentials import CredentialManager

    row: Any
    if store == "model_hub":
        row = ApiKey(
            organization=organization, workspace=workspace, provider=provider, key=key
        )
    else:
        row = AgentccProviderCredential(
            organization=organization,
            workspace=workspace,
            provider_name=provider,
            encrypted_credentials=CredentialManager.encrypt({"api_key": key}),
            base_url=f"https://api.{provider}.com",
        )
    row.disable_auto_workspace_assignment = True
    row.save()
    saved = type(row).no_workspace_objects.get(pk=row.pk)
    assert saved.workspace_id == (workspace.id if workspace else None)


@pytest.fixture
def team_workspaces(user, organization):
    """Two workspaces that are not the default one, with no context bound.

    The default workspace's managers also show organization-wide rows, so it
    would hide a lookup that depends on the bound workspace.
    """
    from accounts.models.workspace import Workspace

    workspaces = [
        Workspace.objects.create(
            name=f"{name} {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        for name in ("Own", "Sibling")
    ]
    clear_workspace_context()
    yield workspaces
    clear_workspace_context()


def _context(bound, workspace, organization):
    """Suggestions run with the request's workspace bound, the jobs with none."""
    if not bound:
        return nullcontext()
    return workspace_context(workspace, organization=organization)


_BOTH_STORES = pytest.mark.parametrize("store", ["model_hub", "gateway"])
_BOTH_CONTEXTS = pytest.mark.parametrize("bound", [True, False], ids=["request", "job"])


@pytest.mark.django_db
@_BOTH_STORES
@_BOTH_CONTEXTS
def test_a_key_saved_in_another_workspace_is_never_used(
    store, bound, monkeypatch, organization, team_workspaces
):
    _use_self_hosted_install(monkeypatch)
    own, sibling = team_workspaces
    scope = {"organization_id": str(organization.id), "workspace_id": str(own.id)}
    _save_key(store, organization, sibling, "sk-sibling")

    with _context(bound, own, organization):
        assert _lookup_org_byok_key("openai", **scope) is None
        with pytest.raises(PromptGenerateCredentialsError) as missing:
            resolve_prompt_generate_llm_config(**scope)
        monkeypatch.setenv("PROMPT_GENERATE_MODEL", "gpt-5.1")
        with pytest.raises(PromptGenerateCredentialsError, match="OPENAI_API_KEY"):
            resolve_prompt_generate_llm_config(**scope)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")
        override = resolve_prompt_generate_llm_config(**scope)
        monkeypatch.delenv("PROMPT_GENERATE_MODEL")
        from_env = resolve_prompt_generate_llm_config(**scope)

    assert str(missing.value) == MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE
    assert (override.source, override.api_key) == ("env_override", "sk-env-openai")
    assert (from_env.source, from_env.api_key) == ("env_fallback", "sk-env-openai")

    # The next provider's organization-wide key goes before the deployment key.
    _save_key(store, organization, None, "sk-org-anthropic", provider="anthropic")
    with _context(bound, own, organization):
        saved = resolve_prompt_generate_llm_config(**scope)

    assert (saved.source, saved.provider) == ("org_byok_fallback", "anthropic")
    assert saved.api_key == "sk-org-anthropic"


@pytest.mark.django_db
@_BOTH_STORES
@_BOTH_CONTEXTS
def test_without_a_workspace_only_an_organization_wide_key_is_used(
    store, bound, monkeypatch, organization, team_workspaces
):
    _use_self_hosted_install(monkeypatch)
    own, _sibling = team_workspaces
    _save_key(store, organization, own, "sk-own")

    with _context(bound, own, organization):
        assert (
            _lookup_org_byok_key(
                "openai", organization_id=organization.id, workspace_id=own.id
            )
            == "sk-own"
        )
        assert _lookup_org_byok_key("openai", organization_id=organization.id) is None
        with pytest.raises(PromptGenerateCredentialsError):
            resolve_prompt_generate_llm_config(organization_id=organization.id)


@pytest.mark.django_db
@_BOTH_STORES
@_BOTH_CONTEXTS
def test_an_organization_wide_key_is_used_in_every_workspace(
    store, bound, monkeypatch, organization, team_workspaces
):
    _use_self_hosted_install(monkeypatch)
    own, _sibling = team_workspaces
    _save_key(store, organization, None, "sk-org")

    for workspace_id in (own.id, None):
        scope = {"organization_id": organization.id, "workspace_id": workspace_id}
        with _context(bound, own, organization):
            monkeypatch.delenv("PROMPT_GENERATE_MODEL", raising=False)
            default = resolve_prompt_generate_llm_config(**scope)
            monkeypatch.setenv("PROMPT_GENERATE_MODEL", "gpt-5.1")
            override = resolve_prompt_generate_llm_config(**scope)

        assert (default.source, default.api_key) == ("org_byok_fallback", "sk-org")
        assert (override.source, override.api_key) == ("env_override", "sk-org")


@pytest.mark.django_db
@_BOTH_CONTEXTS
def test_the_workspace_key_goes_before_a_newer_organization_wide_key(
    bound, organization, team_workspaces
):
    own, sibling = team_workspaces
    _save_key("model_hub", organization, own, "sk-own")
    _save_key("model_hub", organization, None, "sk-org")
    _save_key("model_hub", organization, sibling, "sk-sibling")

    with _context(bound, own, organization):
        key = _lookup_org_byok_key(
            "openai", organization_id=organization.id, workspace_id=own.id
        )

    assert key == "sk-own"


@pytest.mark.django_db
@_BOTH_CONTEXTS
@pytest.mark.parametrize(
    ("own_store", "org_store"), [("gateway", "model_hub"), ("model_hub", "gateway")]
)
def test_the_workspace_key_goes_before_an_organization_wide_key_of_the_other_store(
    own_store, org_store, bound, monkeypatch, organization, team_workspaces
):
    _use_self_hosted_install(monkeypatch)
    own, sibling = team_workspaces
    _save_key(own_store, organization, own, "sk-own")
    _save_key(org_store, organization, None, "sk-org")

    # Another workspace, or none, still gets the organization-wide key.
    for workspace_id, expected in (
        (own.id, "sk-own"),
        (sibling.id, "sk-org"),
        (None, "sk-org"),
    ):
        scope = {"organization_id": organization.id, "workspace_id": workspace_id}
        with _context(bound, own, organization):
            monkeypatch.delenv("PROMPT_GENERATE_MODEL", raising=False)
            default = resolve_prompt_generate_llm_config(**scope)
            monkeypatch.setenv("PROMPT_GENERATE_MODEL", "gpt-5.1")
            override = resolve_prompt_generate_llm_config(**scope)

        assert (default.source, default.api_key) == ("org_byok_fallback", expected)
        assert (override.source, override.api_key) == ("env_override", expected)


@pytest.mark.django_db
@_BOTH_CONTEXTS
@pytest.mark.parametrize("in_workspace", [True, False], ids=["workspace", "org"])
def test_model_hub_goes_before_the_gateway_in_the_same_scope(
    in_workspace, bound, organization, team_workspaces
):
    own, _sibling = team_workspaces
    saved_in = own if in_workspace else None
    _save_key("model_hub", organization, saved_in, "sk-model-hub")
    _save_key("gateway", organization, saved_in, "sk-gateway")

    with _context(bound, own, organization):
        key = _lookup_org_byok_key(
            "openai", organization_id=organization.id, workspace_id=own.id
        )

    assert key == "sk-model-hub"


@pytest.mark.django_db
@_BOTH_CONTEXTS
def test_an_unusable_workspace_key_does_not_hide_the_organization_wide_key(
    bound, organization, team_workspaces
):
    """A rejected key and a key for another base URL are skipped in each store."""
    from agentcc.models.provider_credential import AgentccProviderCredential

    own, _sibling = team_workspaces
    _save_key("model_hub", organization, own, "sk-rejected")
    ApiKey.no_workspace_objects.update(auth_failed_at=timezone.now())
    _save_key("gateway", organization, own, "sk-custom-host")
    AgentccProviderCredential.no_workspace_objects.update(
        base_url="https://llm.internal.example.com"
    )
    _save_key("model_hub", organization, None, "sk-org")

    with _context(bound, own, organization):
        key = _lookup_org_byok_key(
            "openai", organization_id=organization.id, workspace_id=own.id
        )

    assert key == "sk-org"


def test_self_hosted_uses_the_deployment_key_without_a_saved_key(monkeypatch):
    _use_self_hosted_install(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key", return_value=None
    ) as lookup:
        resolved = resolve_prompt_generate_llm_config(
            organization_id="org-1", workspace_id="ws-1"
        )

    assert [call.args[0] for call in lookup.call_args_list] == [
        "openrouter",
        "openai",
        "anthropic",
    ]
    assert resolved.source == "env_fallback"
    assert resolved.provider == "openai"
    assert resolved.model_name == "gpt-4o-mini"
    assert resolved.api_key == "sk-env-openai"


def test_self_hosted_prefers_vertex_then_bedrock_over_a_saved_key(
    monkeypatch, tmp_path
):
    _use_self_hosted_install(monkeypatch)
    _use_vertex_file(monkeypatch, tmp_path, _SERVICE_ACCOUNT)
    monkeypatch.setenv(
        "BEDROCK_SONNET_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test",
    )

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
        return_value="sk-org",
    ):
        vertex = resolve_prompt_generate_llm_config(organization_id="org-1")
        monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
        bedrock = resolve_prompt_generate_llm_config(organization_id="org-1")
        monkeypatch.delenv("BEDROCK_SONNET_ARN")
        saved = resolve_prompt_generate_llm_config(organization_id="org-1")

    assert (vertex.source, vertex.api_key) == ("platform_default", None)
    assert (bedrock.source, bedrock.api_key) == ("bedrock_default", None)
    assert (saved.source, saved.api_key) == ("org_byok_fallback", "sk-org")


@pytest.mark.parametrize("credential", _GOOGLE_CREDENTIALS, ids=lambda c: c["type"])
def test_self_hosted_uses_vertex_only_with_a_complete_credentials_file(
    credential, monkeypatch, tmp_path
):
    _use_self_hosted_install(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")
    _use_vertex_file(monkeypatch, tmp_path, credential)
    assert resolve_prompt_generate_llm_config().source == "platform_default"

    incomplete = [
        {name: value for name, value in credential.items() if name != missing}
        for missing in credential
    ]
    incomplete += [{**credential, name: " "} for name in credential]
    for content in incomplete:
        _use_vertex_file(monkeypatch, tmp_path, content)
        resolved = resolve_prompt_generate_llm_config()
        assert (resolved.source, resolved.api_key) == (
            "env_fallback",
            "sk-env-openai",
        ), content


_AWS_TOKEN_TYPE = "urn:ietf:params:aws:token-type:aws4_request"
_AWS_SOURCE_WITHOUT_ID = {
    "url": "http://169.254.169.254/latest/meta-data/iam/security-credentials",
    "regional_cred_verification_url": (
        "https://sts.{region}.amazonaws.com?Action=GetCallerIdentity&Version=2011-06-15"
    ),
}
_AWS_SOURCE = {"environment_id": "aws1", **_AWS_SOURCE_WITHOUT_ID}
_FILE_SOURCE = {"file": "/var/run/token"}
_URL_SOURCE = {"url": "http://localhost:8080/token"}
_JSON_FORMAT = {"type": "json", "subject_token_field_name": "id_token"}
_BOTH_CERTIFICATE_OPTIONS = {
    "certificate_config_location": "/etc/certificate.json",
    "use_default_certificate_config": True,
}


def _assert_vertex_is_used(monkeypatch, tmp_path, content):
    """Both the automatic choice and a Vertex AI override use the file."""
    _use_self_hosted_install(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")
    _use_vertex_file(monkeypatch, tmp_path, content)

    default = resolve_prompt_generate_llm_config()
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "vertex_ai/gemini-4-neon")
    override = resolve_prompt_generate_llm_config()

    assert (default.source, default.provider) == ("platform_default", "vertex_ai")
    assert (override.source, override.provider) == ("env_override", "vertex_ai")
    assert default.api_key is None
    assert override.api_key is None


def _assert_vertex_is_not_used(monkeypatch, tmp_path, content):
    """The automatic choice skips the file and a Vertex AI override is refused."""
    _use_self_hosted_install(monkeypatch)
    _use_vertex_file(monkeypatch, tmp_path, content)
    monkeypatch.setenv(
        "BEDROCK_SONNET_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test",
    )

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
        return_value="sk-org",
    ):
        bedrock = resolve_prompt_generate_llm_config(organization_id="org-1")
        monkeypatch.delenv("BEDROCK_SONNET_ARN")
        saved = resolve_prompt_generate_llm_config(organization_id="org-1")
        monkeypatch.setenv("PROMPT_GENERATE_MODEL", "vertex_ai/gemini-4-neon")
        generator = PromptGenerator()
        with pytest.raises(PromptGenerateCredentialsError) as refused:
            configure_prompt_generator_llm(generator, organization_id="org-1")

    assert bedrock.source == "bedrock_default"
    assert (saved.source, saved.api_key) == ("org_byok_fallback", "sk-org")
    assert "requires Vertex AI credentials" in str(refused.value)
    assert "GOOGLE_APPLICATION_CREDENTIALS" in str(refused.value)
    assert generator.llm is None


@pytest.mark.parametrize(
    "content",
    [
        _external_account({"file": "/var/run/token", "format": {"type": "text"}}),
        _external_account({**_FILE_SOURCE, "format": _JSON_FORMAT}),
        _external_account({"url": "http://localhost:8080/token"}),
        _external_account({"executable": {"command": "/usr/bin/get-token --json"}}),
        _external_account({"certificate": {"use_default_certificate_config": True}}),
        _external_account(
            {"certificate": {"certificate_config_location": "/etc/certificate.json"}}
        ),
        _external_account(_AWS_SOURCE, subject_token_type=_AWS_TOKEN_TYPE),
    ],
    ids=[
        "file",
        "json-file",
        "url",
        "executable",
        "certificate",
        "certificate-file",
        "aws",
    ],
)
def test_self_hosted_vertex_accepts_each_external_account_source(
    content, monkeypatch, tmp_path
):
    _assert_vertex_is_used(monkeypatch, tmp_path, content)


@pytest.mark.parametrize(
    "content",
    [
        # An external account whose source says nothing about where the token is.
        _external_account({"format": {"type": "text"}}),
        _external_account({"file": "  "}),
        _external_account({"file": ["/var/run/token"]}),
        _external_account({"url": ""}),
        _external_account({"executable": {"command": " "}}),
        _external_account({"executable": "/usr/bin/get-token"}),
        _external_account({"certificate": {"use_default_certificate_config": False}}),
        _external_account(
            {**_AWS_SOURCE, "environment_id": " "}, subject_token_type=_AWS_TOKEN_TYPE
        ),
        _external_account(
            {**_AWS_SOURCE, "regional_cred_verification_url": ""},
            subject_token_type=_AWS_TOKEN_TYPE,
        ),
        # The AWS token type needs an AWS source, and its "url" is not a token URL.
        _external_account(_AWS_SOURCE_WITHOUT_ID, subject_token_type=_AWS_TOKEN_TYPE),
        _external_account(_FILE_SOURCE, subject_token_type=_AWS_TOKEN_TYPE),
        _external_account(
            {**_AWS_SOURCE, "environment_id": "aws2"},
            subject_token_type=_AWS_TOKEN_TYPE,
        ),
        # Any other token type cannot have an AWS source.
        _external_account(_AWS_SOURCE),
        # A JSON token needs the name of its field.
        _external_account({**_FILE_SOURCE, "format": {"type": "json"}}),
        _external_account({**_URL_SOURCE, "format": {"type": "json"}}),
        _external_account(
            {**_FILE_SOURCE, "format": {**_JSON_FORMAT, "subject_token_field_name": ""}}
        ),
        _external_account({**_FILE_SOURCE, "format": {"type": "xml"}}),
        _external_account({**_FILE_SOURCE, "format": "json"}),
        # Only one source, and only one certificate option.
        _external_account({**_FILE_SOURCE, **_URL_SOURCE}),
        _external_account(
            {**_FILE_SOURCE, "certificate": {"use_default_certificate_config": True}}
        ),
        _external_account({"certificate": _BOTH_CERTIFICATE_OPTIONS}),
        {"type": "service_account"},
        {"type": ["service_account"]},
        {**_SERVICE_ACCOUNT, "type": "unknown"},
        {**_GOOGLE_CREDENTIALS[-1], "source_credentials": {"type": "authorized_user"}},
        # google-auth does not impersonate from an impersonated credential.
        {**_GOOGLE_CREDENTIALS[-1], "source_credentials": _GOOGLE_CREDENTIALS[-1]},
    ],
)
def test_self_hosted_incomplete_vertex_file_does_not_hide_other_credentials(
    content, monkeypatch, tmp_path
):
    _assert_vertex_is_not_used(monkeypatch, tmp_path, content)


_REFRESHABLE_USER = next(
    c for c in _GOOGLE_CREDENTIALS if c["type"] == "external_account_authorized_user"
)


def _token_user(**fields):
    """An external account user with an access token and no refresh fields."""
    return {
        "type": "external_account_authorized_user",
        "token": "synthetic-access-token",
        "expiry": "2027-01-01T13:00:00Z",
        **fields,
    }


def _impersonated_from(source):
    """A complete impersonation file, apart from its ``source_credentials``."""
    return {**_GOOGLE_CREDENTIALS[-1], "source_credentials": source}


@pytest.fixture
def noon(monkeypatch):
    """Stop the resolver's clock at 2027-01-01 12:00 UTC."""
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._utcnow",
        lambda: datetime(2027, 1, 1, 12, 0),
    )


@pytest.mark.parametrize(
    "source",
    [
        _token_user(),
        _token_user(expiry="2027-01-01T13:00:00.123456Z"),
        _token_user(expiry="2027-01-01T12:05:01Z"),
        _REFRESHABLE_USER,
        {**_token_user(expiry="2027-01-01T11:00:00Z"), **_REFRESHABLE_USER},
    ],
    ids=[
        "fresh-token",
        "fraction-of-a-second",
        "just-over-the-margin",
        "refreshable",
        "expired-token-but-refreshable",
    ],
)
def test_self_hosted_vertex_impersonates_from_an_external_account_user(
    source, noon, monkeypatch, tmp_path
):
    _assert_vertex_is_used(monkeypatch, tmp_path, _impersonated_from(source))


@pytest.mark.parametrize(
    "content",
    [
        _impersonated_from(_token_user(expiry="2027-01-01T11:00:00Z")),
        _impersonated_from(_token_user(expiry="2027-01-01T12:01:00Z")),
        _impersonated_from(_token_user(expiry="2027-01-01T12:05:00Z")),
        _impersonated_from(_token_user(expiry=None)),
        _impersonated_from(_token_user(expiry="")),
        _impersonated_from(_token_user(expiry="tomorrow")),
        _impersonated_from(_token_user(expiry="2027-13-01T13:00:00Z")),
        _impersonated_from(_token_user(expiry="2027-01-01T13:00:00+00:00")),
        _impersonated_from(_token_user(expiry=1798808400)),
        _impersonated_from(_token_user(token=" ")),
        _impersonated_from(_token_user(token=None)),
        _impersonated_from(_token_user(type="authorized_user")),
        # On its own, a user credential is refreshed when it is loaded.
        _token_user(),
    ],
    ids=[
        "expired",
        "expires-in-a-minute",
        "expires-at-the-margin",
        "no-expiry",
        "blank-expiry",
        "expiry-not-a-date",
        "expiry-not-a-real-date",
        "expiry-with-an-offset",
        "expiry-not-text",
        "blank-token",
        "no-token",
        "other-user-type",
        "standalone-token",
    ],
)
def test_self_hosted_vertex_skips_a_user_token_it_cannot_rely_on(
    content, noon, monkeypatch, tmp_path
):
    _assert_vertex_is_not_used(monkeypatch, tmp_path, content)


def test_the_token_clock_is_utc_without_a_timezone():
    now = _utcnow()

    assert now.tzinfo is None
    assert abs(timezone.now().replace(tzinfo=None) - now) < timedelta(minutes=1)


def test_self_hosted_vertex_claude_override_never_uses_an_anthropic_key(
    monkeypatch, tmp_path
):
    _use_self_hosted_install(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    model = "vertex_ai/claude-3-5-sonnet-v2@20241022"
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", model)

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
        side_effect=AssertionError("a Vertex AI override must not read saved keys"),
    ):
        _use_vertex_file(monkeypatch, tmp_path, _SERVICE_ACCOUNT)
        resolved = resolve_prompt_generate_llm_config(organization_id="org-1")
        _use_vertex_file(monkeypatch, tmp_path, {"type": "service_account"})
        with pytest.raises(PromptGenerateCredentialsError) as refused:
            resolve_prompt_generate_llm_config(organization_id="org-1")

    assert (resolved.source, resolved.provider) == ("env_override", "vertex_ai")
    assert resolved.model_name == model
    assert resolved.api_key is None
    assert "requires Vertex AI credentials" in str(refused.value)
    assert "ANTHROPIC_API_KEY" not in str(refused.value)


@pytest.mark.parametrize(
    ("model", "explicit", "provider"),
    [
        ("vertex_ai/claude-3-5-sonnet-v2@20241022", None, "vertex_ai"),
        ("VERTEX_AI/claude-3-5-sonnet-v2@20241022", None, "vertex_ai"),
        ("vertex_ai/claude-3-5-sonnet-v2@20241022", "anthropic", "anthropic"),
        ("openrouter/anthropic/claude-sonnet-4-6", None, "openrouter"),
        (
            "arn:aws:bedrock:us-east-1:123456789012:inference-profile/claude",
            None,
            "aws_bedrock_anthropic",
        ),
        ("bedrock/anthropic.claude-sonnet-4-6", None, "aws_bedrock_anthropic"),
        ("anthropic/claude-sonnet-4-6", None, "anthropic"),
        ("claude-sonnet-4-6", None, "anthropic"),
    ],
)
def test_self_hosted_claude_override_uses_the_provider_its_name_gives(
    model, explicit, provider, monkeypatch, tmp_path
):
    _use_self_hosted_install(monkeypatch)
    _use_vertex_file(monkeypatch, tmp_path, _SERVICE_ACCOUNT)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", model)
    if explicit is not None:
        monkeypatch.setenv("PROMPT_GENERATE_PROVIDER", explicit)

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
        return_value="sk-saved",
    ):
        resolved = resolve_prompt_generate_llm_config(organization_id="org-1")

    assert resolved.provider == provider
    uses_saved_key = provider in ("anthropic", "openrouter")
    assert resolved.api_key == ("sk-saved" if uses_saved_key else None)


def test_self_hosted_vertex_calls_skip_the_local_gateway(monkeypatch, tmp_path):
    _use_self_hosted_install(monkeypatch)
    _use_vertex_file(monkeypatch, tmp_path, _SERVICE_ACCOUNT)

    generator = PromptGenerator()
    with (
        patch("agentic_eval.core.llm.llm.genai.Client"),
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=MagicMock(),
        ),
    ):
        resolved = configure_prompt_generator_llm(generator)

    assert resolved.source == "platform_default"
    llm: Any = generator.llm
    assert llm._gateway_client is None
    assert llm._async_gateway_client is None


@pytest.mark.parametrize(
    ("model", "provider", "env_var"),
    [
        ("openrouter/openai/gpt-4o-mini", "openrouter", "OPENROUTER_API_KEY"),
        ("gpt-5.1", "openai", "OPENAI_API_KEY"),
        ("anthropic/claude-sonnet-4-6", "anthropic", "ANTHROPIC_API_KEY"),
        ("groq/llama-3.3-70b-versatile", "groq", "GORQ_API_KEY"),
        ("groq/llama-3.3-70b-versatile", "groq", "GROQ_API_KEY"),
    ],
)
def test_self_hosted_override_uses_the_saved_key_then_the_deployment_key(
    model, provider, env_var, monkeypatch
):
    _use_self_hosted_install(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", model)
    saved: dict[str, str] = {}

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
        side_effect=lambda name, **_scope: saved.get(name),
    ):
        with pytest.raises(PromptGenerateCredentialsError) as missing:
            resolve_prompt_generate_llm_config(organization_id="org-1")
        monkeypatch.setenv(env_var, "env-key")
        from_env = resolve_prompt_generate_llm_config(organization_id="org-1")
        saved[provider] = "saved-key"
        from_org = resolve_prompt_generate_llm_config(organization_id="org-1")

    assert "Provider API Keys" in str(missing.value)
    assert env_var in str(missing.value)
    assert (from_env.source, from_env.provider) == ("env_override", provider)
    assert from_env.api_key == "env-key"
    assert from_org.api_key == "saved-key"


@pytest.fixture
def local_gateway_clients():
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=MagicMock(),
        ),
    ):
        yield


@pytest.mark.parametrize(
    ("saved_key", "env_key"),
    [("sk-xai", None), ("sk-xai", "sk-xai"), ("sk-xai", " sk-xai "), (None, "sk-xai")],
    ids=["saved", "same", "same-with-spaces", "environment"],
)
@pytest.mark.usefixtures("local_gateway_clients")
def test_self_hosted_xai_override_calls_xai_with_its_key(
    saved_key, env_key, monkeypatch
):
    _use_self_hosted_install(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "xai/grok-3")
    if env_key is not None:
        monkeypatch.setenv("XAI_API_KEY", env_key)

    generator = PromptGenerator()
    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
        return_value=saved_key,
    ):
        resolved = configure_prompt_generator_llm(generator, organization_id="org-1")

    assert (resolved.source, resolved.provider) == ("env_override", "xai")
    assert resolved.api_key == "sk-xai"
    llm: Any = generator.llm
    for client in (llm.llm_client, llm.llm_client_async):
        assert client.api_key.strip() == "sk-xai"
        assert client.base_url.host == "api.x.ai"

    response = SimpleNamespace(
        model="grok-3",
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=1, total_tokens=4),
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="answer"), finish_reason="stop"
            )
        ],
    )
    messages = [{"role": "user", "content": "Hello"}]
    llm.llm_client = MagicMock()
    llm.llm_client.chat.completions.create.return_value = response
    llm.llm_client_async = MagicMock()
    llm.llm_client_async.chat.completions.create = AsyncMock(return_value=response)

    assert llm._get_completion_content(messages) == "answer"
    answer = async_to_sync(llm._get_completion_content_async)(messages)
    assert answer == "answer"
    llm.llm_client.chat.completions.create.assert_called_once()
    llm.llm_client_async.chat.completions.create.assert_awaited_once()


@pytest.mark.parametrize(
    ("model", "provider"), [("xai/grok-3", None), ("grok-3", None), ("custom", "xai")]
)
@pytest.mark.usefixtures("local_gateway_clients")
def test_self_hosted_xai_override_reports_two_different_keys(
    model, provider, monkeypatch
):
    from agentic_eval.core.llm.llm import LLM

    _use_self_hosted_install(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", model)
    if provider is not None:
        monkeypatch.setenv("PROMPT_GENERATE_PROVIDER", provider)
    monkeypatch.setenv("XAI_API_KEY", "sk-environment")

    # LLM uses neither key when they differ, so there is no client to call.
    llm: Any = LLM(provider="xai", model_name=model, api_key="sk-saved")
    assert llm.llm_client is None
    assert llm.llm_client_async is None

    generator = PromptGenerator()
    with (
        patch(
            "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
            return_value="sk-saved",
        ),
        pytest.raises(PromptGenerateCredentialsError) as conflict,
    ):
        configure_prompt_generator_llm(generator, organization_id="org-1")

    message = str(conflict.value)
    assert "two different xAI API keys" in message
    assert "saved xAI key" in message
    assert "XAI_API_KEY environment variable" in message
    assert "sk-saved" not in message
    assert "sk-environment" not in message
    assert generator.llm is None


def test_self_hosted_bedrock_override_needs_no_api_key(monkeypatch):
    _use_self_hosted_install(monkeypatch)
    arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test"
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", arn)

    resolved = resolve_prompt_generate_llm_config()

    assert (resolved.source, resolved.provider) == (
        "env_override",
        "aws_bedrock_anthropic",
    )
    assert resolved.model_name == arn
    assert resolved.api_key is None


def test_resolve_falls_back_to_env_provider_keys_in_deterministic_order(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")

    resolved = resolve_prompt_generate_llm_config(default_model_name="")

    assert resolved.source == "env_fallback"
    assert resolved.provider == "openai"
    assert resolved.model_name == "gpt-4o-mini"
    assert resolved.api_key == "sk-env-openai"


def test_resolve_raises_actionable_error_when_no_credentials_exist(monkeypatch):
    _use_self_hosted_install(monkeypatch)

    with pytest.raises(PromptGenerateCredentialsError) as exc_info:
        resolve_prompt_generate_llm_config(default_model_name="")

    message = str(exc_info.value)
    assert message == MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE
    assert message == (
        "No prompt credentials. Add an OpenRouter, OpenAI, or Anthropic key in "
        "Provider API Keys or AI Gateway > Providers, or ask your administrator to "
        "configure Vertex AI, Bedrock, or a deployment key."
    )
    _assert_shown_in_the_ui(message)


# The model name is the deployment's own text: it can be long and is not shown.
_LONG_NAME = "ClickHouse SELECT \n" + "m" * 300


@pytest.mark.parametrize(
    ("model", "provider", "remedy"),
    [
        (None, None, "Provider API Keys"),
        (f"vertex_ai/{_LONG_NAME}", None, "GOOGLE_APPLICATION_CREDENTIALS"),
        (f"vertex_ai/claude-{_LONG_NAME}", None, "GOOGLE_APPLICATION_CREDENTIALS"),
        (_LONG_NAME, "vertex_ai", "GOOGLE_CLOUD_PROJECT"),
        (f"openrouter/{_LONG_NAME}", None, "OPENROUTER_API_KEY"),
        (_LONG_NAME, "openai", "OPENAI_API_KEY"),
        (f"anthropic/{_LONG_NAME}", None, "ANTHROPIC_API_KEY"),
        (f"groq/{_LONG_NAME}", None, "GORQ_API_KEY or GROQ_API_KEY"),
        (f"xai/{_LONG_NAME}", None, "XAI_API_KEY"),
    ],
    ids=[
        "default",
        "vertex",
        "vertex-claude",
        "vertex-by-provider",
        "openrouter",
        "openai",
        "anthropic",
        "groq",
        "xai",
    ],
)
def test_every_missing_credentials_message_is_shown_in_the_ui(
    model, provider, remedy, monkeypatch
):
    _use_self_hosted_install(monkeypatch)
    if model is not None:
        monkeypatch.setenv("PROMPT_GENERATE_MODEL", model)
    if provider is not None:
        monkeypatch.setenv("PROMPT_GENERATE_PROVIDER", provider)

    with pytest.raises(PromptGenerateCredentialsError) as missing:
        resolve_prompt_generate_llm_config()

    _assert_shown_in_the_ui(str(missing.value))
    assert remedy in str(missing.value)


def test_the_xai_conflict_and_cloud_gateway_messages_are_shown_in_the_ui(monkeypatch):
    _use_self_hosted_install(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", f"xai/{_LONG_NAME}")
    monkeypatch.setenv("XAI_API_KEY", "sk-environment")
    with (
        patch(
            "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
            return_value="sk-saved",
        ),
        pytest.raises(PromptGenerateCredentialsError) as conflict,
    ):
        resolve_prompt_generate_llm_config(organization_id="org-1")

    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: True
    )
    with pytest.raises(PromptGenerateCredentialsError) as no_gateway:
        resolve_prompt_generate_llm_config()

    assert "two different xAI API keys" in str(conflict.value)
    _assert_shown_in_the_ui(str(conflict.value))
    assert "AGENTCC_INTERNAL_API_KEY" in str(no_gateway.value)
    _assert_shown_in_the_ui(str(no_gateway.value))


_PROMPT_RUNNERS = pytest.mark.parametrize(
    ("runner", "kind", "id_field", "request_fields"),
    [
        (
            async_generate_prompt_runner,
            "generate",
            "generation_id",
            {"description": "Write a prompt"},
        ),
        (
            async_improve_prompt_runner,
            "improve",
            "improve_id",
            {
                "original_prompt": "Answer",
                "improvement_suggestions": "Shorter",
                "examples": None,
            },
        ),
    ],
    ids=["generate", "improve"],
)


def _recording_ws_manager(organization):
    frames: list[dict[str, Any]] = []

    async def send_json(frame):
        frames.append(frame)

    manager = WebSocketDirectManager(
        organization_id=organization.id,
        channel_name="test-channel",
        session_uuid="session-1",
        channel_layer=None,
        consumer_send_json_func=send_json,
    )
    return manager, frames


@pytest.mark.django_db(transaction=True)
@_PROMPT_RUNNERS
def test_self_hosted_direct_run_shows_the_missing_credentials_message(
    runner, kind, id_field, request_fields, monkeypatch, organization, workspace
):
    """The direct stream ends in one error frame with the message, not a retry hint."""
    from ee.usage.models.usage import APICallLog

    _use_self_hosted_install(monkeypatch)
    run_uuid = uuid.uuid4()
    job = DirectPromptJob(
        kind=kind,
        job_id=f"{kind}_{run_uuid}",
        workspace_id=str(workspace.id),
        org_id=str(organization.id),
        session_uuid="session-1",
        renew=AsyncMock(return_value=True),
        on_denied=AsyncMock(),
    )
    row = APICallLog.objects.create(
        log_id=run_uuid,
        organization=organization,
        workspace=workspace,
        status="processing",
        cost=0,
        config='{"input_tokens": 3}',
        source="run_prompt_gen" if kind == "generate" else "run_prompt_improve",
    )
    monkeypatch.setattr(direct_prompt_settlement, "_admit", lambda *_args: row)
    manager, frames = _recording_ws_manager(organization)
    manager.direct_job = job
    clear_workspace_context()

    async_to_sync(getattr(runner, f"{kind}_prompt_async"))(
        organization_id=str(organization.id),
        user_id=None,
        uid=None,
        workspace=workspace,
        ws_manager=manager,
        **{id_field: job.job_id},
        **request_fields,
    )

    assert job.outcome == "failed"
    assert [frame["type"] for frame in frames] == ["execution_started", "error"]
    assert frames[-1] == {
        "type": "error",
        "status": "error",
        "message": MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE,
        id_field: job.job_id,
        "session_uuid": "session-1",
    }
    row.refresh_from_db()
    assert row.status == "error"


@pytest.mark.django_db(transaction=True)
@_PROMPT_RUNNERS
def test_self_hosted_non_direct_run_shows_the_missing_credentials_message(
    runner, kind, id_field, request_fields, monkeypatch, organization, workspace
):
    _use_self_hosted_install(monkeypatch)
    manager, frames = _recording_ws_manager(organization)

    with (
        patch("ee.usage.services.metering.check_usage", None, create=True),
        patch.object(runner, "log_and_deduct_cost_for_api_request") as deduct,
    ):
        async_to_sync(getattr(runner, f"{kind}_prompt_async"))(
            organization_id=str(organization.id),
            user_id=None,
            uid=None,
            workspace=workspace,
            ws_manager=manager,
            **{id_field: "run-1"},
            **request_fields,
        )

    deduct.assert_not_called()
    assert frames == [
        {
            "type": f"{kind}_prompt",
            id_field: "run-1",
            "status": "error",
            "error": MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE,
            "session_uuid": "session-1",
        }
    ]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (None, MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE),
        ("vertex_ai/claude-3-5-sonnet-v2@20241022", "GOOGLE_APPLICATION_CREDENTIALS"),
        ("groq/llama-3.3-70b-versatile", "GORQ_API_KEY or GROQ_API_KEY"),
    ],
    ids=["default", "vertex-override", "groq-override"],
)
def test_self_hosted_suggestions_return_the_missing_credentials_message(
    model, expected, auth_client, monkeypatch
):
    _use_self_hosted_install(monkeypatch)
    if model is not None:
        monkeypatch.setenv("PROMPT_GENERATE_MODEL", model)

    with patch(
        "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request"
    ) as deduct:
        response = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )

    assert response.status_code == 400
    if model is None:
        assert response.data["message"] == expected
    assert expected in response.data["message"]
    _assert_shown_in_the_ui(response.data["message"])
    deduct.assert_not_called()


def test_configure_prompt_generator_llm_omits_org_id_on_llm_and_keeps_billing_org(
    monkeypatch,
):
    _use_cloud_gateway(monkeypatch)

    generator = SimpleNamespace(
        _config=ModelConfigs.VERTEX_GEMINI_3_8_FLASH,
        llm=None,
        organization_id=None,
    )
    fake_llm_instance = MagicMock()
    org_id = str(uuid.uuid4())

    with patch(
        "agentic_eval.core.llm.llm.LLM", return_value=fake_llm_instance
    ) as mock_llm:
        resolved = configure_prompt_generator_llm(generator, organization_id=org_id)

    assert resolved.source == "platform_default"
    assert resolved.model_name == "vertex_ai/gemini-3.8-flash"
    assert resolved.provider == "vertex_ai"
    assert resolved.api_key is None
    assert generator.llm is fake_llm_instance
    assert generator.organization_id == org_id
    mock_llm.assert_called_once_with(
        model_name="vertex_ai/gemini-3.8-flash",
        temperature=0.2,
        max_tokens=50000,
        provider="vertex_ai",
        api_key=None,
        org_id=None,
        require_gateway=True,
    )


def test_configure_prompt_generator_llm_replaces_empty_model_with_env_fallback(
    monkeypatch,
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")

    generator = SimpleNamespace(
        _config=SimpleNamespace(
            provider="aws_bedrock_anthropic",
            model_name="",
            temperature=0.2,
            max_tokens=8100,
        ),
        llm=None,
        organization_id=None,
    )
    fake_llm_instance = MagicMock()
    org_id = str(uuid.uuid4())

    with patch(
        "agentic_eval.core.llm.llm.LLM", return_value=fake_llm_instance
    ) as mock_llm:
        resolved = configure_prompt_generator_llm(generator, organization_id=org_id)

    assert resolved.model_name == "gpt-4o-mini"
    assert generator.llm is fake_llm_instance
    assert generator._config.model_name == "gpt-4o-mini"
    assert generator._config.provider == "openai"
    assert generator.organization_id == org_id
    mock_llm.assert_called_once_with(
        model_name="gpt-4o-mini",
        temperature=0.2,
        max_tokens=8100,
        provider="openai",
        api_key="sk-env-openai",
        org_id=None,
        require_gateway=False,
    )


@pytest.mark.asyncio
async def test_gateway_streaming_works_for_direct_prompt_and_records_cost(monkeypatch):
    """Streaming stages on Cloud route through the internal gateway without X-Org-Id
    and record exact usage for AI credit deduction without needing Vertex creds."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _FakeAsyncStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

        async def aclose(self):
            self.closed = True

    stream_chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="You are "),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="helpful."),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=1000, completion_tokens=500, total_tokens=1500
            ),
        ),
    ]
    fake_stream = _FakeAsyncStream(stream_chunks)
    captured_kwargs = {}

    async def fake_create(**kwargs):
        captured_kwargs.update(kwargs)
        return fake_stream

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )

    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            temperature=0.2,
            max_tokens=50000,
            api_key=None,
            org_id=None,
        )

    direct_job = SimpleNamespace(
        kind="generate",
        job_id=f"generate_{uuid.uuid4()}",
        calls=[],
        partial_text=None,
        partial_activity=None,
        partial_position=None,
        denied=False,
        stop_requested=False,
        outcome=None,
    )
    ws_manager = AsyncMock(direct_job=direct_job)

    with patch(
        "agentic_eval.core.llm.llm.litellm.acompletion",
        side_effect=AssertionError("litellm should not be called"),
    ):
        text = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a support prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-1",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )

    assert text == "You are helpful."
    assert fake_stream.closed is True
    assert captured_kwargs["model"] == "vertex_ai/gemini-3.8-flash"
    assert captured_kwargs["stream"] is True
    assert captured_kwargs["stream_options"] == {"include_usage": True}
    assert "X-Org-Id" not in (captured_kwargs["extra_headers"] or {})
    assert captured_kwargs["extra_headers"] == {
        "x-agentcc-config": '{"fallback":{"enabled":false}}'
    }
    expected_cost = calculate_total_cost(
        "vertex_ai/gemini-3.8-flash",
        {"prompt_tokens": 1000, "completion_tokens": 500},
        platform=True,
    )["total_cost"]
    assert len(direct_job.calls) == 1
    assert direct_job.calls[0]["model"] == "vertex_ai/gemini-3.8-flash"
    assert direct_job.calls[0]["actual_cost"] == pytest.approx(expected_cost)
    assert direct_job.calls[0]["actual_cost"] > 0


@pytest.mark.asyncio
async def test_gateway_streaming_mid_stream_failure_is_terminal_no_replay(monkeypatch):
    """A mid-stream failure after emitting frames must NOT retry, replay WS frames,
    or fall back to Gemini 3.7."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    open_count = 0

    class _FailingStream:
        def __init__(self):
            self.step = 0
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.step == 0:
                self.step += 1
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="Partial "),
                            finish_reason=None,
                        )
                    ],
                    usage=None,
                )
            raise RuntimeError("mid-stream disconnect")

        async def aclose(self):
            self.closed = True

    async def fake_create(**_kwargs):
        nonlocal open_count
        open_count += 1
        return _FailingStream()

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    direct_job = SimpleNamespace(
        kind="generate",
        job_id=f"generate_{uuid.uuid4()}",
        calls=[],
        partial_text=None,
        partial_activity=None,
        partial_position=None,
        denied=False,
        stop_requested=False,
        outcome=None,
    )
    ws_manager = AsyncMock(direct_job=direct_job)

    with (
        patch.object(
            LLM,
            "_handle_final_fallback_async",
            side_effect=AssertionError("fallback must not run after stream started"),
        ),
        pytest.raises(RuntimeError, match="mid-stream disconnect"),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-mid",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )

    assert open_count == 1
    statuses = [
        call.kwargs["status"]
        for call in ws_manager.send_generate_prompt_activity_message.await_args_list
    ]
    assert statuses == ["started", "running"]


@pytest.mark.asyncio
async def test_gateway_guardrail_refusal_and_cloud_failure_fail_closed(monkeypatch):
    """Gateway policy refusals and Cloud gateway errors never escape to direct LiteLLM."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-local-should-never-be-used")

    class _GuardrailRefusal(Exception):
        status_code = 403
        body = {
            "error": {
                "code": "guardrail_blocked",
                "type": "permission_error",
                "message": "Blocked by gateway guardrail",
            }
        }

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=_GuardrailRefusal("blocked"))
            )
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="openai",
            model_name="gpt-5.1",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    with (
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            side_effect=AssertionError(
                "litellm must not be called on guardrail refusal"
            ),
        ),
        pytest.raises(ProviderRequestRefusalError),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-guardrail",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )


@pytest.mark.asyncio
async def test_non_direct_ws_stream_stop_records_usage_and_cancels(monkeypatch):
    """Stopping a non-direct WS stream cancels cleanly without emitting completed."""
    import asyncio

    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _StopStream:
        def __init__(self):
            self.closed = False
            self._chunks = [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="First part"),
                            finish_reason=None,
                        )
                    ],
                    usage=SimpleNamespace(
                        prompt_tokens=50, completion_tokens=10, total_tokens=60
                    ),
                ),
            ]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

        async def aclose(self):
            self.closed = True

    stream = _StopStream()
    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=stream))
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    ws_manager.is_generate_prompt_stopped = AsyncMock(return_value=True)

    with pytest.raises(asyncio.CancelledError):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-stop",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )

    assert stream.closed is True
    assert llm.token_usage["prompt_tokens"] == 50
    statuses = [
        call.kwargs["status"]
        for call in ws_manager.send_generate_prompt_activity_message.await_args_list
    ]
    assert statuses == ["started", "stopped"]


@pytest.mark.asyncio
async def test_gateway_preserves_calculated_max_tokens_for_vertex_models(monkeypatch):
    """Vertex gateway calls keep _prepare_completion_payload's capped max_tokens."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    captured = {}

    async def fake_create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="OK"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10, completion_tokens=2, total_tokens=12
            ),
        )

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            max_tokens=50000,
            api_key=None,
            org_id=None,
        )

    with patch.object(
        LLM,
        "_prepare_completion_payload",
        return_value={
            "model": "vertex_ai/gemini-3.8-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 4096,
            "temperature": 0.2,
        },
    ):
        result = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "hi"}]
        )

    assert result == "OK"
    assert captured["max_tokens"] == 4096


@pytest.mark.asyncio
async def test_gateway_streaming_non_direct_ws_records_usage_and_closes_stream(
    monkeypatch,
):
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _FakeAsyncStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

        async def aclose(self):
            self.closed = True

    fake_stream = _FakeAsyncStream(
        [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="Refined prompt"),
                        finish_reason="stop",
                    )
                ],
                usage=SimpleNamespace(
                    prompt_tokens=200, completion_tokens=100, total_tokens=300
                ),
            ),
            SimpleNamespace(choices=[], usage=None),
        ]
    )
    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=fake_stream))
        )
    )

    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    ws_manager.is_improve_prompt_stopped = AsyncMock(return_value=False)

    with patch(
        "agentic_eval.core.llm.llm.litellm.acompletion",
        side_effect=AssertionError("litellm should not be called"),
    ):
        text = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Refine this"}],
            streaming=True,
            type="improve_id",
            uuid="imp-1",
            current_activity="generate_refined_prompt",
            ws_manager=ws_manager,
        )

    assert text == "Refined prompt"
    assert fake_stream.closed is True
    assert llm.token_usage["prompt_tokens"] == 200
    assert llm.token_usage["completion_tokens"] == 100


@pytest.mark.asyncio
async def test_async_generate_prompt_runner_emits_error_when_credentials_missing(
    monkeypatch,
):
    from model_hub.utils.async_generate_prompt_runner import generate_prompt_async

    _clear_provider_env(monkeypatch)
    org_id = str(uuid.uuid4())
    org = SimpleNamespace(id=org_id)
    ws_manager = MagicMock()
    ws_manager.send_generate_prompt_error_message = AsyncMock()

    fake_generator = MagicMock()
    fake_generator._config = SimpleNamespace(
        provider="aws_bedrock_anthropic",
        model_name="",
        temperature=0.2,
        max_tokens=8100,
    )
    fake_generator._generate_prompt_async = AsyncMock()

    with (
        patch(
            "model_hub.utils.async_generate_prompt_runner.Organization.objects.get",
            return_value=org,
        ),
        patch(
            "model_hub.utils.async_generate_prompt_runner.PromptGenerator",
            return_value=fake_generator,
        ),
        patch(
            "model_hub.utils.async_generate_prompt_runner.log_and_deduct_cost_for_api_request",
            None,
        ),
        patch("ee.usage.services.metering.check_usage", None, create=True),
    ):
        await generate_prompt_async(
            description="Write a support prompt",
            generation_id="gen-1",
            organization_id=org_id,
            user_id=str(uuid.uuid4()),
            uid=None,
            workspace=None,
            ws_manager=ws_manager,
        )

    ws_manager.send_generate_prompt_error_message.assert_awaited_once()
    call_kwargs = ws_manager.send_generate_prompt_error_message.call_args.kwargs
    assert call_kwargs["generation_id"] == "gen-1"
    assert call_kwargs["error"] == MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE
    fake_generator._generate_prompt_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_llm_given_key_arguments_forwards_byok_key_to_litellm_acompletion(
    monkeypatch,
):
    """Explicit api_key on LLM still forwards to litellm.acompletion."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    llm = LLM(
        provider="openrouter",
        model_name="openrouter/openai/gpt-4o-mini",
        api_key="sk-or-byok-only-key",
    )
    assert llm._given_key_arguments() == {"api_key": "sk-or-byok-only-key"}

    captured = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Improved system prompt"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10, completion_tokens=5, total_tokens=15
            ),
        )

    with patch(
        "agentic_eval.core.llm.llm.litellm.acompletion", side_effect=fake_acompletion
    ):
        result = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Improve this"}],
            response_format=None,
        )

    assert result == "Improved system prompt"
    assert captured["api_key"] == "sk-or-byok-only-key"
    assert captured["model"] == "openrouter/openai/gpt-4o-mini"


def test_llm_given_key_arguments_handles_dict_and_empty_key():
    from agentic_eval.core.llm.llm import LLM

    llm_dict = LLM(
        provider="openai",
        model_name="gpt-4o-mini",
        api_key={"api_key": "sk-dict-key", "api_base": "https://proxy.example/v1"},
    )
    assert llm_dict._given_key_arguments() == {
        "api_key": "sk-dict-key",
        "api_base": "https://proxy.example/v1",
    }

    llm_none = LLM.__new__(LLM)
    llm_none.api_key = None
    assert llm_none._given_key_arguments() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "kind", "request_fields"),
    [
        (
            async_generate_prompt_runner,
            "generate",
            {"description": "Write a prompt", "generation_id": "run-1"},
        ),
        (
            async_improve_prompt_runner,
            "improve",
            {
                "original_prompt": "Answer",
                "improvement_suggestions": "Shorter",
                "examples": None,
                "improve_id": "run-1",
            },
        ),
    ],
    ids=["generate", "improve"],
)
async def test_runner_never_sends_the_words_of_a_provider_refusal(
    runner, kind, request_fields
):
    refusal = ProviderRequestRefusalError(
        "not allowed for arn:aws:bedrock:us-east-1:123456789012:inference-profile/x",
        status_code=400,
    )
    generator = SimpleNamespace(
        **{f"_{kind}_prompt_async": AsyncMock(side_effect=refusal)}
    )
    ws_manager = AsyncMock(direct_job=None)

    with (
        patch.object(
            runner.Organization.objects, "get", return_value=SimpleNamespace(id="org-1")
        ),
        patch.object(runner, "close_old_connections"),
        patch("channels.db.close_old_connections"),
        patch.object(runner, "log_and_deduct_cost_for_api_request", None),
        patch.object(runner, "PromptGenerator", return_value=generator),
        patch("model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm"),
        patch("ee.usage.services.metering.check_usage", None, create=True),
    ):
        await getattr(runner, f"{kind}_prompt_async")(
            organization_id="org-1",
            user_id="user-1",
            uid=None,
            workspace=None,
            ws_manager=ws_manager,
            **request_fields,
        )

    send = getattr(ws_manager, f"send_{kind}_prompt_error_message")
    send.assert_awaited_once()
    assert send.await_args.kwargs["error"] == PROVIDER_REFUSED_MESSAGE


@pytest.mark.asyncio
async def test_cloud_gateway_stream_error_fails_closed_without_litellm_escape(
    monkeypatch,
):
    """On Cloud, a gateway failure on streaming must NOT escape to local LiteLLM
    or Gemini 3.7 fallback even if local credentials exist."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-local-must-not-run")

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=RuntimeError("gateway 502"))
            )
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="openai",
            model_name="gpt-5.1",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            side_effect=AssertionError("litellm must not run on Cloud gateway failure"),
        ),
        patch.object(
            LLM,
            "_handle_final_fallback_async",
            side_effect=AssertionError(
                "final fallback must not run on Cloud gateway failure"
            ),
        ),
        pytest.raises(RuntimeError, match="gateway 502"),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-cloud-502",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )


@pytest.mark.django_db(transaction=True)
def test_analyze_prompt_admits_emits_credits_and_refunds_on_failure(
    auth_client: Any,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
    optimization_license: Callable[[bool], None],
) -> None:
    """Prompt Suggestions (analyze-prompt) checks usage, logs APICallLog,
    emits AI credit UsageEvent on success, and refunds on failure."""
    from ee.usage.models.usage import APICallLog

    optimization_license(False)

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")

    emitted: list[Any] = []

    class _FakeSuggestionAgent:
        def __init__(self):
            self.organization_id = None
            self.llm = SimpleNamespace(
                cost={"total_cost": 0.012},
                token_usage={"prompt_tokens": 100, "completion_tokens": 50},
                model_name="vertex_ai/gemini-3.8-flash",
            )

        def _prompt_suggestion(self, payload):
            return f"Make {payload['prompt']} stricter."

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _FakeSuggestionAgent,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda agent, organization_id=None, workspace_id=None: setattr(
            agent, "organization_id", organization_id
        ),
    )

    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ) as mock_check,
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        resp = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )

    assert resp.status_code == 200
    assert mock_check.called
    assert len(emitted) == 1
    assert emitted[0].org_id == str(organization.id)
    assert emitted[0].properties["source"] == "analyze_prompt"
    assert emitted[0].properties["raw_cost_usd"] == "0.012"
    assert APICallLog.objects.filter(
        organization=organization, source="analyze_prompt", status="success"
    ).exists()

    # Failure path marks call_log_row ERROR and refunds deducted cost.
    class _FailingSuggestionAgent(_FakeSuggestionAgent):
        def _prompt_suggestion(self, payload):
            raise RuntimeError("suggestion failed")

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _FailingSuggestionAgent,
    )
    fake_row = MagicMock(status="processing", deducted_cost=1.5)
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=fake_row,
        ),
        patch("ee.usage.utils.usage_entries.refund_cost_for_api_call") as mock_refund,
    ):
        fail_resp = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )

    assert fail_resp.status_code == 400
    assert fake_row.status == "error"
    mock_refund.assert_called_once_with(fake_row)


def test_cloud_without_gateway_key_fails_closed_instead_of_env_fallback(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-must-not-run-on-cloud")
    monkeypatch.setenv(
        "BEDROCK_SONNET_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test",
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: True
    )

    with pytest.raises(
        PromptGenerateCredentialsError, match="AGENTCC_INTERNAL_API_KEY"
    ):
        resolve_prompt_generate_llm_config()


def test_sync_cloud_gateway_and_503_guardrail_fail_closed(monkeypatch):
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _GuardrailUnavailable(Exception):
        status_code = 503
        body = {
            "error": {
                "code": "guardrail_unavailable",
                "type": "service_unavailable",
                "message": "Guardrail service unavailable",
            }
        }

    fake_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=MagicMock(side_effect=_GuardrailUnavailable("down"))
            )
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=fake_gw,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=MagicMock(),
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch.object(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0)),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion",
            side_effect=AssertionError("litellm must not run on guardrail 503"),
        ),
        patch.object(
            LLM,
            "_handle_final_fallback",
            side_effect=AssertionError("Gemini 3.7 fallback must not run on 503"),
        ),
        pytest.raises(_GuardrailUnavailable),
    ):
        llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])

    # Generic gateway 500 on Cloud with require_gateway=True must also fail closed
    # on both sync and non-direct async paths (never escaping to direct LiteLLM).
    sync_500_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=MagicMock(side_effect=RuntimeError("gateway 500"))
            )
        )
    )
    async_500_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=RuntimeError("async gateway 500"))
            )
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=sync_500_gw,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=async_500_gw,
        ),
    ):
        cloud_llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch.object(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0)),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion",
            side_effect=AssertionError("sync litellm must not run on Cloud"),
        ),
        patch.object(
            LLM,
            "_handle_final_fallback",
            side_effect=AssertionError("sync fallback must not run on Cloud"),
        ),
        pytest.raises(RuntimeError, match="gateway 500"),
    ):
        cloud_llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch.object(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0)),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            side_effect=AssertionError("async litellm must not run on Cloud"),
        ),
        patch.object(
            LLM,
            "_handle_final_fallback_async",
            side_effect=AssertionError("async fallback must not run on Cloud"),
        ),
        pytest.raises(RuntimeError, match="async gateway 500"),
    ):
        asyncio.run(
            cloud_llm._get_completion_content_async(
                messages=[{"role": "user", "content": "hi"}],
                streaming=False,
                ws_manager=None,
            )
        )


@pytest.mark.asyncio
async def test_direct_job_does_not_retry_past_unresolved_attempt(monkeypatch):
    """Once a direct_job call records actual_cost=None, retries stop immediately
    so a subsequent success can never settle done with zero usage events."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    attempts = 0

    async def flaky_create(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("transient timeout")
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Plan"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10, completion_tokens=5, total_tokens=15
            ),
        )

    fake_gw = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=flaky_create))
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    direct_job = SimpleNamespace(
        kind="generate",
        job_id=f"generate_{uuid.uuid4()}",
        calls=[],
        partial_text=None,
        partial_activity=None,
        partial_position=None,
        denied=False,
        stop_requested=False,
        outcome=None,
    )
    ws_manager = AsyncMock(direct_job=direct_job)

    with (
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch.object(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0)),
        pytest.raises(TimeoutError),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Plan"}],
            streaming=False,
            ws_manager=ws_manager,
        )

    assert attempts == 1
    assert len(direct_job.calls) == 1
    assert direct_job.calls[0]["actual_cost"] is None


@pytest.mark.asyncio
async def test_non_direct_gateway_stream_without_usage_fails_and_generator_never_publishes_empty(
    monkeypatch,
):
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _NoUsageStream:
        def __init__(self):
            self.closed = False
            self._chunks = [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="Prompt text"),
                            finish_reason="stop",
                        )
                    ],
                    usage=None,
                )
            ]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

        async def aclose(self):
            self.closed = True

    stream = _NoUsageStream()
    fake_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=stream))
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    ws_manager.is_generate_prompt_stopped = AsyncMock(return_value=False)

    with pytest.raises(ValueError, match="billable usage"):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write"}],
            streaming=True,
            type="generation_id",
            uuid="gen-no-usage",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )

    assert stream.closed is True
    statuses = [
        call.kwargs["status"]
        for call in ws_manager.send_generate_prompt_activity_message.await_args_list
    ]
    assert statuses == ["started", "running", "error"]

    # Non-direct PromptGenerator must never send completed on an empty generation stage.
    gen: Any = PromptGenerator.__new__(PromptGenerator)
    gen.llm = None
    gen.organization_id = "org-1"
    gen._get_analysis_and_planning_async = AsyncMock(return_value="plan")
    gen._generate_prompt_content_async = AsyncMock(return_value="")
    gen_ws = AsyncMock(direct_job=None)
    with pytest.raises(ValueError, match="stage returned no text"):
        await gen._generate_prompt_async(
            description="Write a prompt",
            generation_id="gen-empty",
            organization_id="org-1",
            ws_manager=gen_ws,
        )
    gen_ws.send_generate_prompt_completed_message.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
def test_analyze_prompt_rejects_incomplete_usage_and_billing_errors_without_success(
    auth_client, organization, workspace, monkeypatch
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")

    class _IncompleteUsageAgent:
        def __init__(self):
            self.organization_id = None
            self.llm = SimpleNamespace(
                _call_counts={"calls": 3, "own_key": 0, "missing_usage": 1},
                cost={"total_cost": 0.008, "pricing_source": "available_models"},
                token_usage={"prompt_tokens": 100, "completion_tokens": 50},
                model_name="vertex_ai/gemini-3.8-flash",
            )

        def _prompt_suggestion(self, payload):
            return "Suggestion"

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _IncompleteUsageAgent,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda agent, organization_id=None, workspace_id=None: setattr(
            agent, "organization_id", organization_id
        ),
    )

    fake_row = MagicMock(status="processing", deducted_cost=1.0, config="{}")
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=fake_row,
        ),
        patch("ee.usage.services.emitter.emit") as mock_emit,
        patch("ee.usage.utils.usage_entries.refund_cost_for_api_call") as mock_refund,
    ):
        resp = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )

    assert resp.status_code == 400
    assert fake_row.status == "error"
    mock_emit.assert_not_called()
    mock_refund.assert_called_once_with(fake_row)


@pytest.mark.parametrize("provider_override", ["vllm", "xai"])
@pytest.mark.asyncio
async def test_cloud_vllm_and_xai_overrides_route_via_gateway_never_direct(
    monkeypatch, provider_override
):
    """Cloud require_gateway=True must route vllm/xai overrides through the
    internal gateway instead of bypassing to direct provider clients."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    gw_response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="Gateway answer"),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=8, total_tokens=20),
    )
    fake_sync_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=MagicMock(return_value=gw_response))
        )
    )
    fake_async_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=gw_response))
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=fake_sync_gw,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_async_gw,
        ),
    ):
        llm = LLM(
            provider=provider_override,
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch.object(
            LLM,
            "_handle_vllm_completion",
            side_effect=AssertionError("direct vllm must not run on Cloud"),
        ),
    ):
        sync_out = llm._get_completion_content(
            messages=[{"role": "user", "content": "hi"}]
        )
        async_out = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "hi"}],
            streaming=False,
            ws_manager=None,
        )

    assert sync_out == "Gateway answer"
    assert async_out == "Gateway answer"
    fake_sync_gw.chat.completions.create.assert_called_once()
    fake_async_gw.chat.completions.create.assert_awaited_once()


@pytest.mark.django_db(transaction=True)
def test_direct_prompt_settlement_refuses_done_with_zero_calls(
    organization, monkeypatch
):
    from ee.usage.models.usage import APICallLog
    from model_hub.utils import direct_prompt_settlement as terminal

    job_uuid = uuid.uuid4()
    job = SimpleNamespace(kind="generate", job_id=f"generate_{job_uuid}", calls=[])
    row = APICallLog.objects.create(
        log_id=job_uuid,
        organization=organization,
        status="processing",
        cost=0,
        deducted_cost=0.5,
        config="{}",
        source="run_prompt_gen",
    )
    emit_mock, alert_mock = MagicMock(), MagicMock()
    monkeypatch.setattr(terminal, "_emit", emit_mock)
    monkeypatch.setattr(terminal, "_alert", alert_mock)

    outcome, fresh = terminal._settle(row.pk, "done", job, 10, {})
    assert (outcome, fresh) == ("failed", True)
    emit_mock.assert_not_called()
    alert_mock.assert_called_once_with(row.log_id, "done_unresolved")


@pytest.mark.asyncio
async def test_metered_prompt_disables_openai_sdk_hidden_retries(monkeypatch):
    """Real AsyncOpenAI(max_retries=2) must make only 1 HTTP attempt when
    called from a metered direct prompt job (no silent second HTTP call)."""
    import httpx
    from openai import APITimeoutError, AsyncOpenAI

    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    http_attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_attempts
        http_attempts += 1
        if http_attempts == 1:
            raise httpx.ReadTimeout("simulated read timeout", request=request)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "vertex_ai/gemini-3.8-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        )

    real_async_client = AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=2,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=real_async_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    direct_job = SimpleNamespace(
        kind="generate",
        job_id=f"generate_{uuid.uuid4()}",
        calls=[],
        partial_text=None,
        partial_activity=None,
        partial_position=None,
        denied=False,
        stop_requested=False,
        outcome=None,
    )
    ws_manager = AsyncMock(direct_job=direct_job)
    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        pytest.raises(APITimeoutError),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Plan"}],
            streaming=False,
            ws_manager=ws_manager,
        )

    assert http_attempts == 1
    assert len(direct_job.calls) == 1
    assert direct_job.calls[0]["actual_cost"] is None
    await real_async_client.close()


@pytest.mark.parametrize(
    "stage3_behavior",
    ["guardrail_503", "truncated_length", "empty_suggestion"],
)
def test_prompt_suggestion_generator_rejects_failed_truncated_or_empty_stage(
    monkeypatch, stage3_behavior
):
    sug: Any = PromptSuggestionGenerator()
    calls = 0

    class _FakeLLM:
        def __init__(self):
            self.last_finish_reason = "stop"

        def _get_completion_content(self, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.last_finish_reason = "stop"
                return "<analysis>Needs specificity</analysis>"
            if calls == 2:
                self.last_finish_reason = "stop"
                return "<suggestion>Be specific</suggestion>"
            if stage3_behavior == "guardrail_503":
                raise RuntimeError("503 guardrail_unavailable")
            if stage3_behavior == "truncated_length":
                self.last_finish_reason = "length"
                return "<suggestion>Cut off mid sentence"
            self.last_finish_reason = "stop"
            return "<suggestion>   </suggestion>"

    sug.llm = _FakeLLM()
    with pytest.raises((RuntimeError, ValueError)):
        sug._prompt_suggestion(
            {"prompt": "Hello", "example": "World", "feedback": "Improve"}
        )


@pytest.mark.django_db(transaction=True)
def test_analyze_prompt_atomic_settlement_for_emit_and_save_failures(
    auth_client, organization, workspace, monkeypatch
):
    from ee.usage.models.usage import APICallLog

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")

    class _GoodSuggestionAgent:
        def __init__(self):
            self.organization_id = None
            self.llm = SimpleNamespace(
                _call_counts={"calls": 3, "own_key": 0, "missing_usage": 0},
                cost={"total_cost": 0.01, "pricing_source": "available_models"},
                token_usage={"prompt_tokens": 100, "completion_tokens": 50},
                model_name="vertex_ai/gemini-3.8-flash",
            )

        def _prompt_suggestion(self, payload):
            return "Use clear bulleted steps."

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _GoodSuggestionAgent,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda agent, organization_id=None, workspace_id=None: setattr(
            agent, "organization_id", organization_id
        ),
    )

    # 1. Missing request organization -> HTTP 403, never runs unbilled or falls back to user.organization
    with (
        patch(
            "model_hub.views.prompt_template.request_organization", return_value=None
        ),
        patch("ee.usage.services.emitter.emit") as mock_emit_no_org,
    ):
        resp_no_org = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )
    assert resp_no_org.status_code == 403
    mock_emit_no_org.assert_not_called()

    # 2. Failed DB log save -> HTTP 400 and ZERO emitted usage events (on_commit never fires)
    fake_row_save_fail = MagicMock(
        log_id=uuid.uuid4(), status="processing", deducted_cost=1.0, config="{}"
    )
    fake_row_save_fail.save.side_effect = RuntimeError("db write failed")
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=fake_row_save_fail,
        ),
        patch("ee.usage.services.emitter.emit") as mock_emit_save_fail,
        patch("ee.usage.utils.usage_entries.refund_cost_for_api_call") as mock_refund_2,
    ):
        resp_save_fail = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )
    assert resp_save_fail.status_code == 400
    mock_emit_save_fail.assert_not_called()
    mock_refund_2.assert_called_once_with(fake_row_save_fail)

    # 3. Successful save persists usage_event in APICallLog.config and emits on commit
    emitted_events: list[Any] = []
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch("ee.usage.services.emitter.emit", side_effect=emitted_events.append),
    ):
        resp_ok = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )
    assert resp_ok.status_code == 200
    assert len(emitted_events) == 1
    row = (
        APICallLog.objects.filter(organization=organization, source="analyze_prompt")
        .order_by("-created_at")
        .first()
    )
    assert row is not None and row.status == "success"
    assert '"usage_event"' in (row.config or "")


@pytest.mark.asyncio
async def test_cloud_gateway_null_json_200_never_escapes_to_litellm(monkeypatch):
    """If the internal gateway returns HTTP 200 JSON null (None from OpenAI SDK),
    Cloud require_gateway=True must fail closed and never invoke direct LiteLLM."""
    import httpx
    from openai import AsyncOpenAI, OpenAI

    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    sync_client = OpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=0,
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=b"null")
            )
        ),
    )
    async_client = AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=0,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=b"null")
            )
        ),
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=sync_client,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=async_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion",
            side_effect=AssertionError("sync litellm must not run on gateway null"),
        ),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            side_effect=AssertionError("async litellm must not run on gateway null"),
        ),
    ):
        with pytest.raises(ValueError, match="empty response"):
            llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])
        with pytest.raises(ValueError, match="empty response"):
            await llm._get_completion_content_async(
                messages=[{"role": "user", "content": "hi"}],
                streaming=False,
                ws_manager=None,
            )

    sync_client.close()
    await async_client.close()


@pytest.mark.django_db(transaction=True)
def test_analyze_prompt_cloud_fails_before_inference_when_billing_dependency_missing(
    auth_client, monkeypatch
):
    """On Cloud, missing billing dependencies (e.g., UsageEvent unavailable)
    must fail with HTTP 503 BEFORE any LLM inference runs."""
    import sys
    import types

    from ee.usage.models.usage import APICallLog

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: True
    )

    called = False

    class _MustNotRunAgent:
        def __init__(self):
            self.organization_id = None
            self.llm = None

        def _prompt_suggestion(self, payload):
            nonlocal called
            called = True
            return "Should never execute"

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _MustNotRunAgent,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda agent, organization_id=None, workspace_id=None: setattr(
            agent, "organization_id", organization_id
        ),
    )
    # Simulate ee.usage.schemas.events failing to expose UsageEvent at runtime.
    broken_events_mod = types.ModuleType("ee.usage.schemas.events")
    monkeypatch.setitem(sys.modules, "ee.usage.schemas.events", broken_events_mod)

    resp = auth_client.post(
        "/model-hub/prompt-templates/analyze-prompt/",
        {"prompt": "Hello", "explanation": "Be clearer"},
        format="json",
    )
    assert resp.status_code == 503
    assert called is False
    assert not APICallLog.objects.filter(
        source="analyze_prompt", status="success"
    ).exists()


@pytest.mark.asyncio
async def test_gateway_disables_fallback_and_rejects_model_substitution(monkeypatch):
    """Metered prompt calls send x-agentcc-config fallback disabled and reject
    both x-agentcc-fallback-used: true and silent cross-model substitutions."""
    import httpx
    from openai import AsyncOpenAI, OpenAI

    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    seen_configs: list[str] = []

    def _make_handler(*, fallback_header: bool):
        def _handler(request: httpx.Request) -> httpx.Response:
            seen_configs.append(request.headers.get("x-agentcc-config", ""))
            headers: dict[str, str] = {}
            if fallback_header:
                headers["x-agentcc-fallback-used"] = "true"
            if (
                b'"stream":true' in request.content
                or b'"stream": true' in request.content
            ):
                headers["content-type"] = "text/event-stream"
                body = (
                    b'data: {"id":"1","object":"chat.completion.chunk","created":1,'
                    b'"model":"vertex_ai/gemini-3.7-flash","choices":[{"index":0,'
                    b'"delta":{"content":"fallback text"},"finish_reason":"stop"}],'
                    b'"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}\n\n'
                    b"data: [DONE]\n\n"
                )
                return httpx.Response(200, headers=headers, content=body)
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "id": "chatcmpl-fb",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "vertex_ai/gemini-3.7-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "fallback"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 500,
                        "total_tokens": 1500,
                    },
                },
            )

        return _handler

    for fallback_header in (True, False):
        sync_client = OpenAI(
            base_url="http://gateway.test/v1",
            api_key="gw-internal-test-key",
            max_retries=0,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    _make_handler(fallback_header=fallback_header)
                )
            ),
        )
        async_client = AsyncOpenAI(
            base_url="http://gateway.test/v1",
            api_key="gw-internal-test-key",
            max_retries=0,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _make_handler(fallback_header=fallback_header)
                )
            ),
        )
        with (
            patch(
                "ee.usage.services.gateway_llm_client.get_gateway_client",
                return_value=sync_client,
            ),
            patch(
                "ee.usage.services.gateway_llm_client.get_async_gateway_client",
                return_value=async_client,
            ),
        ):
            llm = LLM(
                provider="vertex_ai",
                model_name="vertex_ai/gemini-4-neon",
                api_key=None,
                org_id=None,
                require_gateway=True,
            )

        direct_job = SimpleNamespace(
            kind="generate",
            job_id=f"generate_{uuid.uuid4()}",
            calls=[],
            partial_text=None,
            partial_activity=None,
            partial_position=None,
            denied=False,
            stop_requested=False,
            outcome=None,
        )
        ws_manager = AsyncMock(direct_job=direct_job)
        with (
            patch.object(LLM, "_is_cloud_deployment", return_value=True),
            patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        ):
            with pytest.raises(ValueError, match="substituted"):
                llm._get_completion_content(
                    messages=[{"role": "user", "content": "hi"}]
                )
            with pytest.raises(ValueError, match="substituted"):
                await llm._get_completion_content_async(
                    messages=[{"role": "user", "content": "Plan"}],
                    streaming=False,
                    ws_manager=ws_manager,
                )
            direct_job_stream = SimpleNamespace(
                kind="generate",
                job_id=f"generate_{uuid.uuid4()}",
                calls=[],
                partial_text=None,
                partial_activity=None,
                partial_position=None,
                denied=False,
                stop_requested=False,
                outcome=None,
            )
            ws_stream = AsyncMock(direct_job=direct_job_stream)
            with pytest.raises(ValueError, match="substituted"):
                await llm._get_completion_content_async(
                    messages=[{"role": "user", "content": "Write"}],
                    streaming=True,
                    type="generation_id",
                    uuid=direct_job_stream.job_id,
                    current_activity="generate_initial_prompt",
                    ws_manager=ws_stream,
                )
            if fallback_header:
                ws_stream.send_generate_prompt_activity_message.assert_not_awaited()
            else:
                statuses = [
                    c.kwargs["status"]
                    for c in ws_stream.send_generate_prompt_activity_message.await_args_list
                ]
                assert "running" not in statuses and "completed" not in statuses

        sync_client.close()
        await async_client.close()

    assert len(seen_configs) == 6
    assert all(cfg == '{"fallback":{"enabled":false}}' for cfg in seen_configs)


@pytest.mark.asyncio
async def test_gateway_rejects_differently_priced_aliases_and_model_used_header(
    monkeypatch,
):
    """Cross-provider aliases, differently priced snapshots, and x-agentcc-model-used
    header substitutions (even without fallback flag or body model) must be rejected."""
    import httpx
    from openai import AsyncOpenAI, OpenAI

    from agentic_eval.core.llm import direct_metering
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    # 1. Provider-prefix mismatch & differently priced snapshot must be rejected.
    assert (
        direct_metering.models_match(
            "vertex_ai/gemini-3.8-flash", "openrouter/gemini-3.8-flash"
        )
        is False
    )
    assert (
        direct_metering.models_match("openrouter/openai/gpt-4o", "gpt-4o-2024-05-13")
        is False
    )
    # Differently priced cached_input_per_1M_tokens and unpriced aliases must be rejected.
    assert (
        direct_metering.models_match(
            "openrouter/anthropic/claude-opus-5.5", "claude-opus-5.5"
        )
        is False
    )
    assert (
        direct_metering.models_match(
            "vertex_ai/unknown-synthetic-model", "unknown-synthetic-model"
        )
        is False
    )
    # Exact model and identically priced prefixless Vertex alias still match.
    assert (
        direct_metering.models_match("vertex_ai/gemini-3.8-flash", "gemini-3.8-flash")
        is True
    )

    # 2. x-agentcc-model-used header mismatch with NO fallback flag and NO body model
    #    must be rejected across sync, async non-streaming, and streaming paths.
    def _header_only_handler(request: httpx.Request) -> httpx.Response:
        headers = {"x-agentcc-model-used": "gemini-3.7-flash"}
        if b'"stream":true' in request.content or b'"stream": true' in request.content:
            headers["content-type"] = "text/event-stream"
            body = (
                b'data: {"id":"1","object":"chat.completion.chunk","created":1,'
                b'"choices":[{"index":0,"delta":{"content":"sub"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}\n\n'
                b"data: [DONE]\n\n"
            )
            return httpx.Response(200, headers=headers, content=body)
        return httpx.Response(
            200,
            headers=headers,
            json={
                "id": "chatcmpl-hdr",
                "object": "chat.completion",
                "created": 1700000000,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "sub"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "total_tokens": 1500,
                },
            },
        )

    sync_client = OpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(_header_only_handler)),
    )
    async_client = AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=0,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(_header_only_handler)
        ),
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=sync_client,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=async_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-4-neon",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
    ):
        with pytest.raises(ValueError, match="substituted"):
            llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])
        with pytest.raises(ValueError, match="substituted"):
            await llm._get_completion_content_async(
                messages=[{"role": "user", "content": "Plan"}],
                streaming=False,
                ws_manager=None,
            )
        ws_stream = AsyncMock(direct_job=None)
        with pytest.raises(ValueError, match="substituted"):
            await llm._get_completion_content_async(
                messages=[{"role": "user", "content": "Write"}],
                streaming=True,
                type="generation_id",
                uuid="gen-hdr-sub",
                current_activity="generate_initial_prompt",
                ws_manager=ws_stream,
            )
        ws_stream.send_generate_prompt_activity_message.assert_not_awaited()

    sync_client.close()
    await async_client.close()


@pytest.mark.asyncio
async def test_non_direct_generate_rejects_planning_missing_usage():
    gen: Any = PromptGenerator.__new__(PromptGenerator)
    gen.organization_id = "org-1"
    gen.llm = SimpleNamespace(
        _call_counts={"calls": 1, "own_key": 0, "missing_usage": 1},
        cost={"total_cost": 0.0, "pricing_source": "available_models"},
    )
    gen._get_analysis_and_planning_async = AsyncMock(return_value="Valid plan")
    gen._generate_prompt_content_async = AsyncMock(return_value="Final prompt")
    ws_manager = AsyncMock(direct_job=None)

    with pytest.raises(ValueError, match="complete billable usage"):
        await gen._generate_prompt_async(
            description="Write a prompt",
            generation_id="gen-missing-plan-usage",
            organization_id="org-1",
            ws_manager=ws_manager,
        )

    gen._generate_prompt_content_async.assert_not_awaited()
    ws_manager.send_generate_prompt_completed_message.assert_not_awaited()

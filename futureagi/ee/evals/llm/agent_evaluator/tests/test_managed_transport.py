"""Unit tests for the managed-AI transport fallback in ``AgentEvaluator``.

When an agent eval runs on the *default* client and that client is wired to
the managed Falcon/Turing gateway, the evaluator must route the eval's own
model through its native provider whenever the managed gateway can't be
reached — otherwise the activation client fails with ACTIVATION_FAILED.

``_managed_ai_available()`` answers "is the gateway reachable in this
deployment" via the capability service; ``_provider_for_user_model()`` maps
the user-selected model to a native provider for the fallback path. Both are
static and side-effect free (no DB, no LLM calls) — the capability service is
patched at its module seam.
"""

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentic_eval.core_evals.run_prompt.litellm_models import (
    InvalidProviderKeyError,
    MissingProviderKeyError,
)
from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    ManagedGatewayRequiredError,
)
from ee.falcon_ai.llm_client import FalconLLMClient
from tfc.licensing.types import DeploymentLocation
from tfc.middleware.workspace_context import clear_workspace_context


# ── _provider_for_user_model() ───────────────────────────────────────────
@pytest.mark.parametrize(
    "model,expected",
    [
        # OpenAI family
        ("gpt-4o", "openai"),
        ("gpt-4.1-mini", "openai"),
        ("GPT-4O", "openai"),  # case-insensitive
        ("o1-preview", "openai"),
        ("o3-mini", "openai"),
        ("o4", "openai"),
        ("chatgpt-4o-latest", "openai"),
        ("openai/gpt-4o", "openai"),  # provider-prefixed
        # Anthropic (direct) family
        ("claude-3-5-sonnet", "anthropic"),
        ("anthropic/claude-3-opus", "anthropic"),
        # Bedrock: full inference-profile ARN, bare cross-region profile ids
        # (us./eu./global.), and the explicit bedrock/ prefix. SigV4 auth →
        # works with zero user setup, so these must never fall through to None.
        (
            "bedrock/arn:aws:bedrock:us-east-1:000000000000:inference-profile/"
            "us.anthropic.claude-3-5-sonnet-20240620-v1:0",
            "bedrock",
        ),
        ("us.anthropic.claude-sonnet-4-6", "bedrock"),
        ("eu.anthropic.claude-sonnet-4-6", "bedrock"),
        ("global.anthropic.claude-sonnet-4-5-20250929", "bedrock"),
        ("bedrock/some-managed-profile", "bedrock"),
        # Vertex / Gemini family
        ("vertex_ai/gemini-1.5-pro", "vertex_ai"),  # explicit vertex prefix
        ("gemini-1.5-flash", "vertex_ai"),  # bare gemini family
        # Genuinely unknown → None (caller keeps its existing default)
        ("mistral-large", None),
        ("", None),
        (None, None),
    ],
)
def test_provider_for_user_model(model, expected):
    assert AgentEvaluator._provider_for_user_model(model) == expected


@pytest.mark.parametrize(
    "model",
    [
        "turing_large",
        "turing_large_xl",
        "turing_small",
        "turing_flash",
        "protect",
        "protect_flash",
        "protect_toxicity",
    ],
)
def test_provider_for_user_model_raises_for_managed_only_models(model):
    # Turing/Protect have no direct provider: returning None would strand the
    # eval on the dead managed path. It must raise a clear, actionable error.
    with pytest.raises(ManagedGatewayRequiredError, match="managed"):
        AgentEvaluator._provider_for_user_model(model)


# ── _managed_ai_available() ──────────────────────────────────────────────
def test_managed_ai_available_true_on_cloud_without_calling_check():
    """Cloud always has the managed gateway; per-org Turing entitlement is
    enforced at model selection, so we must not consult check() here."""
    check = MagicMock()
    with (
        patch(
            "tfc.capabilities.service.get_deployment_location",
            return_value=DeploymentLocation.CLOUD,
        ),
        patch("tfc.capabilities.service.check", check),
    ):
        assert AgentEvaluator._managed_ai_available() is True
    check.assert_not_called()


def test_managed_ai_available_true_when_self_hosted_license_includes_falcon():
    with (
        patch(
            "tfc.capabilities.service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch(
            "tfc.capabilities.service.check",
            return_value=SimpleNamespace(allowed=True),
        ) as check,
    ):
        assert AgentEvaluator._managed_ai_available() is True
    check.assert_called_once_with("falcon_ai")


def test_managed_ai_available_false_when_self_hosted_denies_falcon():
    """A self-hosted install whose license omits (or has expired for) managed
    compute must route direct — the previous DeploymentMode.is_ee() check
    returned True here and would have hit a gateway that rejects it."""
    with (
        patch(
            "tfc.capabilities.service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch(
            "tfc.capabilities.service.check",
            return_value=SimpleNamespace(allowed=False),
        ) as check,
    ):
        assert AgentEvaluator._managed_ai_available() is False
    check.assert_called_once_with("falcon_ai")


# ── Self-hosted direct-provider credential resolution ─────────────────────

_OPERATOR_ENV = {
    "OPENAI_API_KEY": "operator-env-openai-key",
    "ANTHROPIC_API_KEY": "operator-env-anthropic-key",
    "FALCON_AI_API_KEY": "operator-env-falcon-key",
    "FALCON_AI_LLM_URL": "https://internal.operator.example",
    # The names alone, as the settings template ships them.
    "FALCON_AI_PROVIDER": "bedrock",
    "FALCON_AI_MODEL": "your-model-id",
    "AGENTCC_GATEWAY_URL": "http://operator-gateway:8080",
    "AGENTCC_INTERNAL_URL": "http://operator-internal:8080",
    "AGENTCC_INTERNAL_API_KEY": "operator-internal-key",
    "AWS_ACCESS_KEY_ID": "AKIAOPERATORENVKEY",
    "AWS_SECRET_ACCESS_KEY": "operator-env-aws-secret",
    "AWS_BEDROCK_REGION": "us-east-1",
    # The names alone, as the settings template ships them.
    "FALCON_AI_PROVIDER": "bedrock",
    "FALCON_AI_MODEL": "your-model-id",
}

_FAKE_VERTEX_SA = {
    "type": "service_account",
    "project_id": "tenant-vertex-proj",
    "private_key_id": "key-1",
    "private_key": "-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n",
    "client_email": "eval@tenant-vertex-proj.iam.gserviceaccount.com",
    "token_uri": "https://oauth2.googleapis.com/token",
    "location": "us-central1",
}


def _make_org_and_workspace(user, label: str):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    clear_workspace_context()
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{label} Org {suffix}")
    ws = Workspace.no_workspace_objects.create(
        name=f"{label} Workspace {suffix}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return org, ws


def _run_capturing_llm_client(evaluator: AgentEvaluator, **run_inputs):
    """Run ``AgentEvaluator.run`` through the real self-hosted fallback path,
    capturing ``agent.llm_client`` at the ``AgentLoop.run`` boundary."""
    captured: list = []

    async def _fake_agent_run(self_loop, *_args, **_kwargs):
        captured.append(self_loop.llm_client)
        verdict = '{"result": "Pass", "explanation": "ok"}'
        self_loop.final_turn_content = verdict
        return {
            "content": verdict,
            "tool_calls": [],
        }

    with (
        patch.object(
            AgentEvaluator, "_managed_ai_available", staticmethod(lambda: False)
        ),
        patch("ee.falcon_ai.agent.AgentLoop.run", new=_fake_agent_run),
    ):
        batch = evaluator.run(**(run_inputs or {"input": "sample text"}))
    assert len(captured) == 1
    return captured[0], batch


@pytest.mark.django_db
class TestSelfHostedDirectProviderCredentials:
    """Direct-provider fallback resolves saved workspace/org credentials first.
    With none saved, a self-hosted install's server-wide OpenAI, Anthropic or
    Bedrock key is used, and its own gateway for Gemini and Vertex AI models, as
    INSTALLATION.md says; never on the managed cloud."""

    @pytest.fixture(autouse=True)
    def _clean_workspace_context(self):
        clear_workspace_context()
        yield
        clear_workspace_context()

    def test_openai_prefers_workspace_key_then_org_fallback_ignoring_env(
        self, user, monkeypatch
    ):
        from model_hub.models.api_key import ApiKey

        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)

        org_a, ws_a = _make_org_and_workspace(user, "OpenAI-A")
        ApiKey.no_workspace_objects.create(
            organization=org_a,
            workspace=None,
            provider="openai",
            key="org-a-openai-key",
        )
        ws_key = ApiKey.no_workspace_objects.create(
            organization=org_a,
            workspace=ws_a,
            provider="openai",
            key="ws-a-openai-key",
        )

        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}} for accuracy.",
            model="gpt-4o",
            organization_id=str(org_a.id),
            workspace_id=str(ws_a.id),
        )
        client, _ = _run_capturing_llm_client(evaluator)
        assert client.provider == "openai"
        assert client.model == "gpt-4o"
        assert client.api_key == "ws-a-openai-key"
        assert client.api_url == "https://api.openai.com"

        # Removing the workspace key falls back to the org-level key.
        ws_key.delete()
        client_org, _ = _run_capturing_llm_client(evaluator)
        assert client_org.api_key == "org-a-openai-key"
        assert client_org.api_url == "https://api.openai.com"

    def test_openai_direct_http_request_sends_saved_key_not_env_sentinel(
        self, user, monkeypatch
    ):
        from model_hub.models.api_key import ApiKey

        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)

        org_a, ws_a = _make_org_and_workspace(user, "OpenAI-HTTP")
        ApiKey.no_workspace_objects.create(
            organization=org_a,
            workspace=ws_a,
            provider="openai",
            key="ws-http-openai-key",
        )
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="openai/gpt-4o",
            organization_id=str(org_a.id),
            workspace_id=str(ws_a.id),
        )
        client, _ = _run_capturing_llm_client(evaluator)
        assert client.model == "gpt-4o"

        sent_calls: list[tuple[str, str, dict]] = []

        class _FakeResponse:
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices": [{"delta": {"content": "ok"}}]}'
                yield "data: [DONE]"

        class _FakeStreamCtx:
            def __init__(self, method, url, json, headers):
                sent_calls.append((method, url, headers))

            async def __aenter__(self):
                return _FakeResponse()

            async def __aexit__(self, *_exc):
                return False

        class _FakeAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            def stream(self, method, url, *, json, headers):
                return _FakeStreamCtx(method, url, json, headers)

        async def _consume():
            chunks = []
            async for chunk in client._stream_openai(
                [{"role": "user", "content": "hi"}]
            ):
                chunks.append(chunk)
            return chunks

        with patch("ee.falcon_ai.llm_client.httpx.AsyncClient", _FakeAsyncClient):
            chunks = asyncio.run(_consume())

        assert len(chunks) == 1
        assert len(sent_calls) == 1
        method, url, headers = sent_calls[0]
        assert method == "POST"
        assert url == "https://api.openai.com/v1/chat/completions"
        assert headers["Authorization"] == "Bearer ws-http-openai-key"
        assert "operator-env" not in str(headers)

    def test_anthropic_uses_saved_org_key_ignoring_falcon_and_anthropic_env(
        self, user, monkeypatch
    ):
        from model_hub.models.api_key import ApiKey

        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)

        org_a, ws_a = _make_org_and_workspace(user, "Anthropic-A")
        ApiKey.no_workspace_objects.create(
            organization=org_a,
            workspace=None,
            provider="anthropic",
            key="org-a-anthropic-key",
        )

        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="claude-sonnet-4-6",
            organization_id=str(org_a.id),
            workspace_id=str(ws_a.id),
        )
        client, _ = _run_capturing_llm_client(evaluator)
        assert client.provider == "anthropic"
        assert client.model == "claude-sonnet-4-6"
        assert client.api_key == "org-a-anthropic-key"
        assert client.api_url == "https://api.anthropic.com"

    def test_vertex_ai_uses_saved_service_account_ignoring_internal_gateway_key(
        self, user, monkeypatch
    ):
        from model_hub.models.api_key import ApiKey

        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)

        org_a, ws_a = _make_org_and_workspace(user, "Vertex-A")
        ApiKey.no_workspace_objects.create(
            organization=org_a,
            workspace=ws_a,
            provider="vertex_ai",
            config_json=_FAKE_VERTEX_SA,
        )

        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="vertex_ai/gemini-2.5-pro",
            organization_id=str(org_a.id),
            workspace_id=str(ws_a.id),
        )
        client, _ = _run_capturing_llm_client(evaluator)
        assert client.provider == "vertex_ai"
        assert client.model == "google/gemini-2.5-pro"
        assert client.api_key == ""
        assert client.api_url == (
            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/"
            "tenant-vertex-proj/locations/us-central1/endpoints/openapi"
        )
        assert client._openai_chat_completions_url() == (
            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/"
            "tenant-vertex-proj/locations/us-central1/endpoints/openapi"
            "/chat/completions"
        )
        assert client.vertex_credentials is not None
        assert client.vertex_credentials["project_id"] == "tenant-vertex-proj"

    def test_bedrock_uses_saved_aws_credentials_and_passes_explicit_boto3_keys(
        self, user, monkeypatch
    ):
        from model_hub.models.api_key import ApiKey

        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)

        org_a, ws_a = _make_org_and_workspace(user, "Bedrock-A")
        ApiKey.no_workspace_objects.create(
            organization=org_a,
            workspace=ws_a,
            provider="bedrock",
            config_json={
                "aws_access_key_id": "AKIATENANTBEDROCK",
                "aws_secret_access_key": "tenant-bedrock-secret",
                "aws_region_name": "eu-west-1",
            },
        )

        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="us.anthropic.claude-sonnet-4-6",
            organization_id=str(org_a.id),
            workspace_id=str(ws_a.id),
        )
        client, _ = _run_capturing_llm_client(evaluator)
        assert client.provider == "bedrock"
        assert client.model == "us.anthropic.claude-sonnet-4-6"
        assert client.aws_access_key_id == "AKIATENANTBEDROCK"
        assert client.aws_secret_access_key == "tenant-bedrock-secret"
        assert client.bedrock_region == "eu-west-1"

        with patch("boto3.client") as boto_client:
            client._bedrock_client()
        boto_client.assert_called_once_with(
            "bedrock-runtime",
            region_name="eu-west-1",
            aws_access_key_id="AKIATENANTBEDROCK",
            aws_secret_access_key="tenant-bedrock-secret",
        )

    @pytest.mark.parametrize(
        ("model", "key_name", "api_url"),
        [
            ("gpt-4o", "OPENAI_API_KEY", "https://api.openai.com"),
            ("claude-sonnet-4-6", "ANTHROPIC_API_KEY", "https://api.anthropic.com"),
        ],
    )
    def test_server_wide_key_is_used_when_no_key_is_saved(
        self, user, monkeypatch, settings, model, key_name, api_url
    ):
        """One provider key in .env is enough for agent evaluators, also when
        the workspace that has a saved key is another one."""
        from accounts.models.workspace import Workspace
        from model_hub.models.api_key import ApiKey

        monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
        settings.CLOUD_DEPLOYMENT = ""
        for env_key in _OPERATOR_ENV:
            monkeypatch.delenv(env_key, raising=False)
        monkeypatch.setenv(key_name, "operator-key-from-env-file")
        org, ws = _make_org_and_workspace(user, f"Server-Key-{key_name}")
        other = Workspace.objects.create(
            name=f"Other {uuid.uuid4().hex[:8]}",
            organization=org,
            is_active=True,
            created_by=user,
        )
        ApiKey.no_workspace_objects.create(
            organization=org,
            workspace=other,
            provider="openai" if key_name == "OPENAI_API_KEY" else "anthropic",
            key="other-workspace-key",
        )
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model=model,
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

        client, _ = _run_capturing_llm_client(evaluator)

        assert client.model == model
        assert client.api_key == "operator-key-from-env-file"
        assert client.api_url == api_url

    def test_server_aws_identity_is_used_when_no_bedrock_key_is_saved(
        self, user, monkeypatch, settings
    ):
        monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
        settings.CLOUD_DEPLOYMENT = ""
        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)
        org, ws = _make_org_and_workspace(user, "Server-Bedrock")
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="us.anthropic.claude-sonnet-4-6",
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

        client, _ = _run_capturing_llm_client(evaluator)

        assert client.provider == "bedrock"
        with patch("boto3.client") as boto_client:
            client._bedrock_client()
        boto_client.assert_called_once_with("bedrock-runtime", region_name="us-east-1")

    def test_server_bedrock_api_key_is_used_when_no_bedrock_key_is_saved(
        self, user, monkeypatch, settings
    ):
        """A Bedrock API key is enough: the AWS SDK sends it as a bearer token
        and has no other AWS credentials to report."""
        monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
        settings.CLOUD_DEPLOYMENT = ""
        for env_key in _OPERATOR_ENV:
            monkeypatch.delenv(env_key, raising=False)
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "operator-bedrock-api-key")
        monkeypatch.setattr(
            "boto3.Session", lambda: SimpleNamespace(get_credentials=lambda: None)
        )
        org, ws = _make_org_and_workspace(user, "Server-Bedrock-Api-Key")
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="us.anthropic.claude-sonnet-4-6",
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

        client, _ = _run_capturing_llm_client(evaluator)

        assert client.provider == "bedrock"
        assert client.model == "us.anthropic.claude-sonnet-4-6"
        with patch("boto3.client") as boto_client:
            client._bedrock_client()
        boto_client.assert_called_once_with("bedrock-runtime", region_name="us-west-2")

    def test_the_operators_own_claude_address_needs_no_key(
        self, user, monkeypatch, settings
    ):
        """A model address of the operator's own can add the key itself. The
        OpenAI client cannot send a call without one, so there it is needed."""
        monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
        settings.CLOUD_DEPLOYMENT = ""
        for env_key in _OPERATOR_ENV:
            monkeypatch.delenv(env_key, raising=False)
        monkeypatch.setenv("FALCON_AI_LLM_URL", "https://proxy.example")
        org, ws = _make_org_and_workspace(user, "Server-Claude-Address")
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="claude-sonnet-4-6",
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

        client, _ = _run_capturing_llm_client(evaluator)

        assert client.provider == "anthropic"
        assert client.api_key == ""
        assert client._anthropic_messages_url() == "https://proxy.example/v1/messages"
        with pytest.raises(MissingProviderKeyError):
            evaluator._resolve_direct_provider_client_kwargs("openai", "gpt-4o")

    @pytest.mark.parametrize(
        "model", ["gemini/gemini-2.5-flash", "vertex_ai/gemini-3.7-flash"]
    )
    def test_the_installs_gateway_is_used_when_no_google_key_is_saved(
        self, user, monkeypatch, settings, model
    ):
        monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
        settings.CLOUD_DEPLOYMENT = ""
        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)
        org, ws = _make_org_and_workspace(user, "Server-Gateway")
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model=model,
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

        client, _ = _run_capturing_llm_client(evaluator)

        assert client.provider == "vertex_ai"
        # The gateway routes on the full name.
        assert client.model == model
        assert client.api_key == "operator-internal-key"
        assert client._openai_chat_completions_url() == (
            "http://operator-internal:8080/v1/chat/completions"
        )

    def test_a_saved_google_key_wins_over_the_installs_gateway(self, user, monkeypatch):
        from model_hub.models.api_key import ApiKey

        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)
        org, ws = _make_org_and_workspace(user, "Saved-Gemini")
        ApiKey.no_workspace_objects.create(
            organization=org, workspace=ws, provider="gemini", key="ws-gemini-key"
        )
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="gemini/gemini-2.5-flash",
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

        client, _ = _run_capturing_llm_client(evaluator)

        assert client.api_key == "ws-gemini-key"
        assert client._openai_chat_completions_url() == (
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        )

    @pytest.mark.parametrize(
        ("model", "provider"),
        [
            ("gpt-4o", "openai"),
            ("claude-sonnet-4-6", "anthropic"),
            ("us.anthropic.claude-sonnet-4-6", "bedrock"),
            ("gemini/gemini-2.5-flash", "vertex_ai"),
            ("vertex_ai/gemini-3.7-flash", "vertex_ai"),
        ],
    )
    def test_a_saved_key_that_is_not_usable_is_never_replaced(
        self, user, monkeypatch, settings, model, provider
    ):
        monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
        settings.CLOUD_DEPLOYMENT = ""
        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)
        org, ws = _make_org_and_workspace(user, f"Unusable-{provider}")
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model=model,
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

        with (
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_models"
                ".LiteLLMModelManager.get_provider_api_key",
                side_effect=InvalidProviderKeyError(provider, "not usable"),
            ),
            pytest.raises(InvalidProviderKeyError),
        ):
            evaluator._resolve_direct_provider_client_kwargs(provider, model)

    @pytest.mark.parametrize(
        ("model", "provider"),
        [
            ("gpt-4o", "openai"),
            ("claude-sonnet-4-6", "anthropic"),
            ("us.anthropic.claude-sonnet-4-6", "bedrock"),
            ("gemini-2.5-pro", "vertex_ai"),
            ("vertex_ai/gemini-2.5-pro", "vertex_ai"),
        ],
    )
    def test_the_managed_clouds_own_keys_are_never_used(
        self, user, monkeypatch, settings, model, provider
    ):
        settings.CLOUD_DEPLOYMENT = "US"
        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "operator-bedrock-api-key")
        org, ws = _make_org_and_workspace(user, f"Cloud-{provider}")
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model=model,
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

        with pytest.raises(MissingProviderKeyError):
            evaluator._resolve_direct_provider_client_kwargs(provider, model)

    @pytest.mark.parametrize(
        ("model", "expected_provider"),
        [
            ("gpt-4o", "openai"),
            ("claude-sonnet-4-6", "anthropic"),
            ("gemini-2.5-pro", "vertex_ai"),
            ("vertex_ai/gemini-2.5-pro", "vertex_ai"),
            ("us.anthropic.claude-sonnet-4-6", "bedrock"),
        ],
    )
    def test_missing_provider_key_fails_before_http_or_bedrock_client(
        self, user, monkeypatch, model, expected_provider
    ):
        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)
        # The server has no provider key or model address of its own either:
        # Compose passes them blank.
        for env_key in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "FALCON_AI_API_KEY",
            "FALCON_AI_LLM_URL",
            "AGENTCC_INTERNAL_API_KEY",
            "AWS_BEARER_TOKEN_BEDROCK",
        ):
            monkeypatch.setenv(env_key, "")
        monkeypatch.setattr(
            "boto3.Session", lambda: SimpleNamespace(get_credentials=lambda: None)
        )

        org_b, ws_b = _make_org_and_workspace(user, f"NoKey-{expected_provider}")
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model=model,
            organization_id=str(org_b.id),
            workspace_id=str(ws_b.id),
        )
        agent_run = AsyncMock()
        http_client = MagicMock()
        boto_client = MagicMock()

        with (
            patch.object(
                AgentEvaluator, "_managed_ai_available", staticmethod(lambda: False)
            ),
            patch("ee.falcon_ai.agent.AgentLoop.run", new=agent_run),
            patch("ee.falcon_ai.llm_client.httpx.AsyncClient", http_client),
            patch("boto3.client", boto_client),
            pytest.raises(MissingProviderKeyError) as exc_info,
        ):
            evaluator.run(input="sample text")

        assert exc_info.value.provider == expected_provider
        agent_run.assert_not_awaited()
        http_client.assert_not_called()
        boto_client.assert_not_called()

    @pytest.mark.parametrize("org_id", [None, ""])
    def test_missing_organization_fails_closed_before_inference(
        self, monkeypatch, org_id
    ):
        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)

        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="gpt-4o",
            organization_id=org_id,
            workspace_id=None,
        )
        agent_run = AsyncMock()
        with (
            patch.object(
                AgentEvaluator, "_managed_ai_available", staticmethod(lambda: False)
            ),
            patch("ee.falcon_ai.agent.AgentLoop.run", new=agent_run),
            pytest.raises(MissingProviderKeyError) as exc_info,
        ):
            evaluator.run(input="sample text")

        assert exc_info.value.provider == "openai"
        agent_run.assert_not_awaited()

    def test_bedrock_bearer_key_without_aws_keys_raises_invalid_key_before_boto3(
        self, user, monkeypatch
    ):
        from model_hub.models.api_key import ApiKey

        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)

        org_a, ws_a = _make_org_and_workspace(user, "Bedrock-Bearer")
        ApiKey.no_workspace_objects.create(
            organization=org_a,
            workspace=ws_a,
            provider="bedrock",
            config_json={
                "api_key": "bedrock-bearer-only-token",
                "aws_region_name": "us-west-2",
            },
        )
        evaluator = AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model="us.anthropic.claude-sonnet-4-6",
            organization_id=str(org_a.id),
            workspace_id=str(ws_a.id),
        )
        boto_client = MagicMock()
        with (
            patch.object(
                AgentEvaluator, "_managed_ai_available", staticmethod(lambda: False)
            ),
            patch("boto3.client", boto_client),
            pytest.raises(InvalidProviderKeyError) as exc_info,
        ):
            evaluator.run(input="sample text")

        assert exc_info.value.provider == "bedrock"
        boto_client.assert_not_called()


# ── The model the agent's client ran on ──────────────────────────────────
_VERDICT = '{"result": "Pass", "explanation": "The answer is grounded."}'
_MULTIMODAL_MODEL = "stub-multimodal-model"


def _run_agent_choosing_its_client(
    evaluator, llm_override, location, *, direct=None, tokens=(120, 30)
):
    """Run ``_run_agent`` with the evaluator choosing and building its client.

    The loop starts on the default client ``AgentLoop.__init__`` builds. Only
    the loop's run, the tool registry, the tool context, direct-provider
    credential lookup and the deployment location are stubbed. Returns the
    agent result and the client it ran on.
    """
    agent = MagicMock()
    agent.llm_client = FalconLLMClient()
    agent.final_turn_content = _VERDICT
    agent.run = AsyncMock(
        return_value={
            "content": _VERDICT,
            "tool_calls": [],
            "input_tokens": tokens[0],
            "output_tokens": tokens[1],
        }
    )
    direct = direct or (
        lambda raw_model: (
            raw_model,
            {
                "api_key": "test-direct-provider-key",
                "api_url": "https://api.openai.com",
            },
        )
    )
    with (
        patch("ee.falcon_ai.agent.AgentLoop", return_value=agent),
        patch("ai_tools.registry.registry"),
        patch.object(evaluator, "_build_tool_context", return_value=MagicMock()),
        patch.object(
            evaluator,
            "_resolve_direct_provider_client_kwargs",
            side_effect=lambda _provider, raw_model: direct(raw_model),
        ),
        patch(
            "tfc.capabilities.service.get_deployment_location",
            return_value=location,
        ),
        patch(
            "tfc.capabilities.service.check",
            return_value=SimpleNamespace(allowed=False),
        ),
    ):
        result = evaluator._run_agent(
            "Judge whether the answer is grounded.", llm_override=llm_override
        )
    return result, agent.llm_client


@pytest.mark.parametrize(
    "model,media,location,ran_on",
    [
        ("gpt-4o", None, DeploymentLocation.CLOUD, "falcon_ai"),
        ("turing_small", None, DeploymentLocation.CLOUD, "turing_small"),
        ("turing_small", "pdf", DeploymentLocation.CLOUD, "turing_large_xl"),
        ("gpt-4o", "audio", DeploymentLocation.CLOUD, _MULTIMODAL_MODEL),
        ("gpt-4o", None, DeploymentLocation.SELF_HOSTED, "gpt-4o"),
    ],
    ids=[
        "managed-default-in-cloud",
        "turing-alias",
        "turing-with-pdf",
        "other-model-with-audio",
        "self-hosted-direct",
    ],
)
def test_the_evaluator_exposes_the_model_its_client_ran_on(
    model, media, location, ran_on, monkeypatch
):
    """In cloud a configured gpt-4o runs on the managed model falcon_ai and a
    Turing alias on itself. Audio or PDF moves a Turing model to
    turing_large_xl and any other model to the multimodal setting's model. A
    self-hosted install without managed AI runs the configured model."""
    monkeypatch.setenv("FALCON_MULTIMODAL_PROVIDER", "openai")
    monkeypatch.setenv("FALCON_MULTIMODAL_MODEL", _MULTIMODAL_MODEL)
    evaluator = AgentEvaluator(
        rule_prompt="Is the answer grounded?", model=model, output_type="Pass/Fail"
    )
    evaluator._current_eval_id = "eval-1"
    # The client override _evaluate hands to _run_agent for this input.
    llm_override = (
        evaluator._build_llm_override(evaluator._model_cfg)
        if evaluator._is_turing
        else None
    )
    if media:
        llm_override = evaluator._resolve_multimodal_override(media)

    agent_result, client = _run_agent_choosing_its_client(
        evaluator, llm_override, location
    )
    eval_result = evaluator._build_result(agent_result, runtime_ms=5)

    assert client.model == ran_on
    assert getattr(evaluator, "ran_on_model", None) == ran_on
    # The result and its metadata name the configured model, as before.
    assert eval_result["model"] == model
    metadata = json.loads(eval_result["metadata"])
    assert set(metadata) == {
        "usage",
        "cost",
        "response_time",
        "explanation",
        "agent_metadata",
    }
    assert metadata["agent_metadata"]["model_used"] == model
    assert set(metadata["agent_metadata"]) == {
        "model_used",
        "mode",
        "iterations",
        "tool_calls_count",
        "tools_used",
    }
    assert "ran_on_model" not in json.dumps(eval_result)
    if ran_on != model:
        assert ran_on not in json.dumps(eval_result)


@pytest.mark.parametrize(
    "credentials,cost",
    [
        ({"vertex_credentials": {"project_id": "test"}}, 0.135),
        ({"api_key": "test-direct-provider-key"}, 0.1575),
    ],
    ids=["vertex-service-account", "gemini-api-key"],
)
def test_a_direct_gemini_run_is_priced_at_the_service_that_ran_it(
    credentials, cost, monkeypatch
):
    from datetime import timedelta

    from agentic_eval.core_evals.run_prompt import model_pricing

    after = model_pricing.TOKEN_PRICES_FROM + timedelta(days=1)
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: after)
    evaluator = AgentEvaluator(
        rule_prompt="Is the answer grounded?",
        model="gemini-2.5-pro",
        output_type="Pass/Fail",
    )
    evaluator._current_eval_id = "eval-1"

    _run_agent_choosing_its_client(
        evaluator,
        None,
        DeploymentLocation.SELF_HOSTED,
        direct=lambda raw_model: (f"google/{raw_model}", dict(credentials)),
        tokens=(100_000, 1_000),
    )

    assert evaluator.cost["total_cost"] == pytest.approx(cost)


def test_a_protect_run_after_an_agent_run_exposes_no_model_its_client_ran_on():
    """An evaluator that ran an agent evaluation can run again. A Protect
    evaluation makes a single gateway call and builds no agent client, so after
    it the evaluator exposes no model rather than the earlier run's model."""
    evaluator = AgentEvaluator(
        rule_prompt="Is the answer grounded?", model="gpt-4o", output_type="Pass/Fail"
    )
    evaluator._current_eval_id = "eval-1"
    _run_agent_choosing_its_client(evaluator, None, DeploymentLocation.CLOUD)
    assert evaluator.ran_on_model == "falcon_ai"

    gateway = MagicMock()
    gateway._try_gateway_completion.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="<label>Passed</label>"
                    "<explanation>The text is polite.</explanation>"
                )
            )
        ]
    )
    with patch("agentic_eval.core.llm.llm.LLM", return_value=gateway):
        batch = evaluator.run(
            call_type="protect", eval_name="toxicity", input="Have a nice day."
        )

    assert batch.eval_results[0]["output"] == "Passed"
    assert evaluator.ran_on_model is None

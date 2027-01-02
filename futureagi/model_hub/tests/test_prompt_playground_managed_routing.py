"""Tests for Prompt Playground managed-credit routing and rejected-BYOK visibility."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.utils import timezone
from openai.types import CompletionUsage
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from agentic_eval.core_evals.run_prompt.litellm_models import (
    InvalidCustomModelKeyError,
    InvalidProviderKeyError,
    LiteLLMModelManager,
    MissingProviderKeyError,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
    LLMHandler,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.services.model_route import (
    MODE_BYOK,
    MODE_MANAGED,
    MODE_UNAVAILABLE,
    OP_RUN_PROMPT,
    PAYER_FUTURE_AGI_CREDITS,
    PAYER_OWN_PROVIDER_KEY,
    InsufficientCreditError,
    ManagedRouteRefused,
    MockGatewayManagedRouting,
    managed_routing_port,
)
from model_hub.services.provider_key_auth import ProviderKeyRejectedError
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

MODELS_LIST_URL = "/model-hub/api/models_list/"
OPTIONS_URL = "/model-hub/develops/retrieve_run_prompt_options/"


def _pick_chat_model(provider: str) -> str:
    return next(
        str(m["model_name"])
        for m in AVAILABLE_MODELS
        if isinstance(m, dict)
        and m.get("providers") == provider
        and m.get("mode") == "chat"
    )


def _pick_non_chat_model(provider: str) -> str:
    return next(
        str(m["model_name"])
        for m in AVAILABLE_MODELS
        if isinstance(m, dict)
        and m.get("providers") == provider
        and m.get("mode") != "chat"
    )


OPENAI_CHAT_MODEL = _pick_chat_model("openai")
ANTHROPIC_CHAT_MODEL = _pick_chat_model("anthropic")
OPENAI_NON_CHAT_MODEL = _pick_non_chat_model("openai")


def _fake_completion(text: str = "managed reply", model: str = OPENAI_CHAT_MODEL):
    usage = SimpleNamespace(
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        prompt_tokens_details=None,
    )
    message = SimpleNamespace(content=text, tool_calls=None, reasoning_content=None)
    choice = SimpleNamespace(message=message, finish_reason="stop")
    return SimpleNamespace(model=model, choices=[choice], usage=usage)


def _fake_stream_chunks(parts: list[str], model: str = OPENAI_CHAT_MODEL):
    chunks = []
    for part in parts:
        delta = SimpleNamespace(content=part, tool_calls=None, reasoning_content=None)
        chunks.append(
            SimpleNamespace(
                model=model,
                choices=[SimpleNamespace(delta=delta)],
                usage=None,
            )
        )
    usage = CompletionUsage(
        prompt_tokens=8,
        completion_tokens=4,
        total_tokens=12,
    )
    chunks.append(SimpleNamespace(model=model, choices=[], usage=usage))
    return chunks


@pytest.fixture
def tenant_scope(db):
    clear_workspace_context()
    org = Organization.objects.create(
        name=f"Managed Routing Org {uuid.uuid4().hex[:6]}"
    )
    user = User.objects.create_user(
        email=f"pmr-{uuid.uuid4().hex[:8]}@example.invalid",
        password="Synthetic-Password-123!",
        name="Synthetic User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    ws = Workspace.objects.create(
        name="Default Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    auth_key = OrgApiKey.no_workspace_objects.create(
        name=f"Synthetic Key {uuid.uuid4().hex[:8]}",
        api_key=f"synth-api-{uuid.uuid4().hex}",
        secret_key=f"synth-secret-{uuid.uuid4().hex}",
        type="user",
        user=user,
        organization=org,
        workspace=ws,
        enabled=True,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=auth_key.api_key,
        HTTP_X_SECRET_KEY=auth_key.secret_key,
    )
    set_workspace_context(workspace=ws, organization=org, user=user)
    yield SimpleNamespace(org=org, ws=ws, user=user, client=client)
    clear_workspace_context()


def _create_api_key(
    org: Organization,
    *,
    provider: str,
    key: str = "sk-synthetic-test-key-0001",
    workspace: Workspace | None = None,
    auth_error_class: str | None = None,
    auth_failure_count: int | None = None,
    auth_failed_at=None,
) -> ApiKey:
    row = ApiKey.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        provider=provider,
        key=key,
        auth_error_class=auth_error_class,
        auth_failure_count=auth_failure_count,
        auth_failed_at=auth_failed_at,
    )
    if workspace is None:
        ApiKey.no_workspace_objects.filter(pk=row.pk).update(workspace=None)
        row.refresh_from_db()
    return row


# =============================================================================
# 1. LiteLLMModelManager rejected-BYOK precedence
# =============================================================================


@pytest.mark.django_db
class TestAuthRejectedProviderResolution:
    def test_default_get_available_providers_stays_backward_compatible(
        self, tenant_scope
    ):
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="openai",
            auth_error_class="AuthenticationError",
            auth_failure_count=18,
            auth_failed_at=timezone.now(),
        )
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="anthropic",
        )

        # Default behavior keeps configured keys for backward compatibility.
        all_saved = LiteLLMModelManager.get_available_providers(
            tenant_scope.org.id, workspace_id=tenant_scope.ws.id
        )
        assert all_saved == {"openai", "anthropic"}

        healthy_only = LiteLLMModelManager.get_available_providers(
            tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            exclude_auth_rejected=True,
        )
        assert healthy_only == {"anthropic"}

        rejected = LiteLLMModelManager.get_auth_rejected_providers(
            tenant_scope.org.id, workspace_id=tenant_scope.ws.id
        )
        assert rejected == {"openai"}

    def test_rejected_workspace_key_shadows_healthy_org_key(self, tenant_scope):
        _create_api_key(
            tenant_scope.org,
            workspace=None,
            provider="openai",
            key="sk-org-healthy-0001",
        )
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="openai",
            key="sk-ws-rejected-0001",
            auth_error_class="AuthenticationError",
            auth_failure_count=5,
            auth_failed_at=timezone.now(),
        )

        assert LiteLLMModelManager.get_auth_rejected_providers(
            tenant_scope.org.id, workspace_id=tenant_scope.ws.id
        ) == {"openai"}
        assert (
            LiteLLMModelManager.get_available_providers(
                tenant_scope.org.id,
                workspace_id=tenant_scope.ws.id,
                exclude_auth_rejected=True,
            )
            == set()
        )

    def test_healthy_workspace_key_shadows_rejected_org_key(self, tenant_scope):
        _create_api_key(
            tenant_scope.org,
            workspace=None,
            provider="openai",
            key="sk-org-rejected-0001",
            auth_error_class="AuthenticationError",
            auth_failure_count=5,
            auth_failed_at=timezone.now(),
        )
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="openai",
            key="sk-ws-healthy-0001",
        )

        assert (
            LiteLLMModelManager.get_auth_rejected_providers(
                tenant_scope.org.id, workspace_id=tenant_scope.ws.id
            )
            == set()
        )
        assert LiteLLMModelManager.get_available_providers(
            tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            exclude_auth_rejected=True,
        ) == {"openai"}


# =============================================================================
# 2. LiteLLMModelListView & RetrieveRunPromptOptionsView availability contract
# =============================================================================


@pytest.mark.django_db
class TestPromptPlaygroundModelAvailability:
    def test_model_list_byok_managed_rejected_and_self_hosted(self, tenant_scope):
        # Anthropic has a healthy BYOK key; OpenAI has an auth-rejected BYOK key;
        # Gemini has no BYOK key.
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="anthropic",
            key="sk-ant-healthy-0001",
        )
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="openai",
            key="sk-openai-rejected-0001",
            auth_error_class="AuthenticationError",
            auth_failure_count=18,
            auth_failed_at=timezone.now(),
        )
        gemini_chat_model = _pick_chat_model("gemini")

        port = MockGatewayManagedRouting(
            eligible={
                str(tenant_scope.org.id): {
                    OPENAI_CHAT_MODEL,
                    ANTHROPIC_CHAT_MODEL,
                    gemini_chat_model,
                }
            }
        )
        with managed_routing_port(port):
            # Healthy BYOK stays BYOK even when managed-eligible.
            anth_resp = tenant_scope.client.get(
                MODELS_LIST_URL, {"name": ANTHROPIC_CHAT_MODEL}
            )
            assert anth_resp.status_code == 200
            anth_row = anth_resp.json()["results"][0]
            assert anth_row["is_available"] is True
            assert anth_row["credential_mode"] == MODE_BYOK
            assert anth_row["payer"] == PAYER_OWN_PROVIDER_KEY

            # Rejected BYOK stays credential_mode="byok" with is_available=False;
            # NEVER silently promoted to managed credits!
            oai_resp = tenant_scope.client.get(
                MODELS_LIST_URL, {"name": OPENAI_CHAT_MODEL}
            )
            assert oai_resp.status_code == 200
            oai_row = oai_resp.json()["results"][0]
            assert oai_row["is_available"] is False
            assert oai_row["credential_mode"] == MODE_BYOK
            assert oai_row["payer"] == PAYER_OWN_PROVIDER_KEY

            # No BYOK + managed-eligible -> available via Future AGI credits.
            gem_resp = tenant_scope.client.get(
                MODELS_LIST_URL, {"name": gemini_chat_model}
            )
            assert gem_resp.status_code == 200
            gem_row = gem_resp.json()["results"][0]
            assert gem_row["is_available"] is True
            assert gem_row["credential_mode"] == MODE_MANAGED
            assert gem_row["payer"] == PAYER_FUTURE_AGI_CREDITS

            # Non-chat model without healthy BYOK is never promoted to managed.
            non_chat_resp = tenant_scope.client.get(
                MODELS_LIST_URL, {"name": OPENAI_NON_CHAT_MODEL}
            )
            assert non_chat_resp.status_code == 200
            non_chat_row = non_chat_resp.json()["results"][0]
            assert non_chat_row["is_available"] is False
            assert non_chat_row["credential_mode"] == MODE_BYOK
            assert non_chat_row["payer"] == PAYER_OWN_PROVIDER_KEY

        # Self-hosted / default port: managed routing is completely inert.
        gem_oss_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": gemini_chat_model}
        )
        assert gem_oss_resp.status_code == 200
        gem_oss_row = gem_oss_resp.json()["results"][0]
        assert gem_oss_row["is_available"] is False
        assert gem_oss_row["credential_mode"] == MODE_UNAVAILABLE
        assert gem_oss_row["payer"] is None

    def test_rejected_byok_does_not_block_org_custom_model_of_same_provider(
        self, tenant_scope
    ):
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="openai",
            key="sk-openai-rejected-0002",
            auth_error_class="AuthenticationError",
            auth_failure_count=4,
            auth_failed_at=timezone.now(),
        )
        CustomAIModel.no_workspace_objects.create(
            user_model_id="my-custom-openai-model",
            provider="openai",
            input_token_cost=0.001,
            output_token_cost=0.002,
            organization=tenant_scope.org,
            workspace=tenant_scope.ws,
            user=tenant_scope.user,
            key_config={"key": "sk-custom-healthy-0001"},
        )

        custom_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": "my-custom-openai-model"}
        )
        assert custom_resp.status_code == 200
        custom_row = custom_resp.json()["results"][0]
        assert custom_row["is_available"] is True
        assert custom_row["credential_mode"] == MODE_BYOK
        assert custom_row["payer"] == PAYER_OWN_PROVIDER_KEY

        builtin_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": OPENAI_CHAT_MODEL}
        )
        assert builtin_resp.status_code == 200
        builtin_row = builtin_resp.json()["results"][0]
        assert builtin_row["is_available"] is False
        assert builtin_row["credential_mode"] == MODE_BYOK
        assert builtin_row["payer"] == PAYER_OWN_PROVIDER_KEY

    def test_retrieve_run_prompt_options_surfaces_managed_and_rejected_byok(
        self, tenant_scope
    ):
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="openai",
            key="sk-openai-rejected-0003",
            auth_error_class="AuthenticationError",
            auth_failure_count=18,
            auth_failed_at=timezone.now(),
        )
        port = MockGatewayManagedRouting(
            eligible={
                str(tenant_scope.org.id): {OPENAI_CHAT_MODEL, ANTHROPIC_CHAT_MODEL}
            }
        )
        with managed_routing_port(port):
            resp = tenant_scope.client.get(OPTIONS_URL)
        assert resp.status_code == 200
        by_name = {m["model_name"]: m for m in resp.json()["result"]["models"]}

        # Rejected OpenAI BYOK stays unavailable BYOK (never promoted to managed).
        assert by_name[OPENAI_CHAT_MODEL]["is_available"] is False
        assert by_name[OPENAI_CHAT_MODEL]["credential_mode"] == MODE_BYOK
        assert by_name[OPENAI_CHAT_MODEL]["payer"] == PAYER_OWN_PROVIDER_KEY

        # Keyless Anthropic chat model becomes available via Future AGI credits.
        assert by_name[ANTHROPIC_CHAT_MODEL]["is_available"] is True
        assert by_name[ANTHROPIC_CHAT_MODEL]["credential_mode"] == MODE_MANAGED
        assert by_name[ANTHROPIC_CHAT_MODEL]["payer"] == PAYER_FUTURE_AGI_CREDITS

        # Default port: keyless Anthropic stays unavailable.
        oss_resp = tenant_scope.client.get(OPTIONS_URL)
        assert oss_resp.status_code == 200
        oss_by_name = {m["model_name"]: m for m in oss_resp.json()["result"]["models"]}
        assert oss_by_name[ANTHROPIC_CHAT_MODEL]["is_available"] is False
        assert oss_by_name[ANTHROPIC_CHAT_MODEL]["credential_mode"] == MODE_UNAVAILABLE
        assert oss_by_name[ANTHROPIC_CHAT_MODEL]["payer"] is None


# =============================================================================
# 3. RunPrompt & LLMHandler execution (sync, async, streaming, error invariants)
# =============================================================================


@pytest.mark.django_db
class TestRunPromptManagedExecution:
    def _make_run_prompt(
        self, tenant_scope, *, model: str = OPENAI_CHAT_MODEL, ws_manager=None
    ):
        return RunPrompt(
            model=model,
            organization_id=tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            messages=[{"role": "user", "content": "Hello"}],
            output_format="string",
            temperature=0.7,
            frequency_penalty=0.0,
            presence_penalty=0.0,
            max_tokens=256,
            top_p=1.0,
            response_format=None,
            tool_choice=None,
            tools=None,
            ws_manager=ws_manager,
        )

    def test_byok_wins_over_managed_when_healthy_key_exists(self, tenant_scope):
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="openai",
            key="sk-byok-healthy-0001",
        )
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        rp = self._make_run_prompt(tenant_scope)

        with (
            managed_routing_port(port),
            patch(
                "model_hub.services.model_route.managed_chat_completion"
            ) as mock_managed,
            patch(
                "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler.LLMHandler._try_gateway_completion",
                return_value=None,
            ),
            patch(
                "litellm.completion",
                return_value=_fake_completion("byok reply"),
            ) as mock_litellm,
        ):
            content, _ = rp.litellm_response(streaming=False)

        assert content == "byok reply"
        mock_litellm.assert_called_once()
        mock_managed.assert_not_called()

    def test_keyless_sync_non_streaming_uses_managed_without_litellm(
        self, tenant_scope
    ):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        rp = self._make_run_prompt(tenant_scope)
        captured: dict = {}

        def _fake_managed_call(binding, request):
            captured["binding"] = binding
            captured["request"] = dict(request)
            return _fake_completion("managed sync reply")

        with (
            managed_routing_port(port),
            patch(
                "model_hub.services.model_route.managed_chat_completion",
                side_effect=_fake_managed_call,
            ) as mock_managed,
            patch("litellm.completion") as mock_litellm,
        ):
            content, value_info = rp.litellm_response(streaming=False)

        assert content == "managed sync reply"
        assert value_info["metadata"]["usage"]["total_tokens"] == 15
        mock_managed.assert_called_once()
        mock_litellm.assert_not_called()
        assert captured["binding"].operation == OP_RUN_PROMPT
        assert captured["binding"].model_name == OPENAI_CHAT_MODEL
        assert "api_key" not in captured["request"]
        assert "custom_llm_provider" not in captured["request"]
        assert rp.api_key is None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_keyless_async_non_streaming_uses_managed_without_litellm(
        self, tenant_scope
    ):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        rp = self._make_run_prompt(tenant_scope)
        captured: dict = {}

        async def _fake_managed_async(binding, request):
            captured["binding"] = binding
            captured["request"] = dict(request)
            return _fake_completion("managed async reply")

        with (
            managed_routing_port(port),
            patch(
                "model_hub.services.model_route.managed_chat_completion_async",
                side_effect=_fake_managed_async,
            ) as mock_managed,
            patch("litellm.acompletion") as mock_litellm,
        ):
            content, _ = await rp.litellm_response_async(streaming=False)

        assert content == "managed async reply"
        mock_managed.assert_called_once()
        mock_litellm.assert_not_called()
        assert captured["binding"].operation == OP_RUN_PROMPT
        assert "api_key" not in captured["request"]

    def test_keyless_sync_streaming_uses_managed_stream(self, tenant_scope):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        ws_manager = MagicMock()
        ws_manager.is_streaming_stopped.return_value = False
        rp = self._make_run_prompt(tenant_scope, ws_manager=ws_manager)
        captured: dict = {}

        def _fake_managed_stream(binding, request):
            captured["request"] = dict(request)
            return iter(_fake_stream_chunks(["Hello ", "world!"]))

        with (
            managed_routing_port(port),
            patch(
                "model_hub.services.model_route.managed_chat_completion",
                side_effect=_fake_managed_stream,
            ) as mock_managed,
            patch("litellm.completion") as mock_litellm,
        ):
            content, _ = rp.litellm_response(
                streaming=True, template_id="tpl-1", version="v1", index=0, max_index=1
            )

        assert content == "Hello world!"
        mock_managed.assert_called_once()
        mock_litellm.assert_not_called()
        assert captured["request"]["stream"] is True
        assert captured["request"]["stream_options"] == {"include_usage": True}
        assert "api_key" not in captured["request"]
        ws_manager.send_started_message.assert_called_once()
        ws_manager.send_completed_message.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_keyless_async_streaming_uses_managed_stream(self, tenant_scope):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        ws_manager = AsyncMock()
        ws_manager.is_streaming_stopped.return_value = False
        rp = self._make_run_prompt(tenant_scope, ws_manager=ws_manager)
        captured: dict = {}

        async def _fake_async_gen():
            for chunk in _fake_stream_chunks(["Async ", "stream!"]):
                yield chunk

        async def _fake_managed_stream_async(binding, request):
            captured["request"] = dict(request)
            return _fake_async_gen()

        with (
            managed_routing_port(port),
            patch(
                "model_hub.services.model_route.managed_chat_completion_async",
                side_effect=_fake_managed_stream_async,
            ) as mock_managed,
            patch("litellm.acompletion") as mock_litellm,
        ):
            content, _ = await rp.litellm_response_async(
                streaming=True, template_id="tpl-2", version="v1", index=0, max_index=1
            )

        assert content == "Async stream!"
        mock_managed.assert_called_once()
        mock_litellm.assert_not_called()
        assert captured["request"]["stream"] is True
        assert captured["request"]["stream_options"] == {"include_usage": True}
        assert "api_key" not in captured["request"]
        ws_manager.send_started_message.assert_awaited_once()
        ws_manager.send_completed_message.assert_awaited_once()

    def test_rejected_byok_never_falls_back_to_managed(self, tenant_scope):
        _create_api_key(
            tenant_scope.org,
            workspace=tenant_scope.ws,
            provider="openai",
            key="sk-rejected-shortcircuit-0001",
            auth_error_class="AuthenticationError",
            auth_failure_count=18,
            auth_failed_at=timezone.now(),
        )
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        rp = self._make_run_prompt(tenant_scope)

        with (
            managed_routing_port(port),
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_response.bind_managed_route"
            ) as mock_bind,
            patch(
                "model_hub.services.model_route.managed_chat_completion"
            ) as mock_managed,
        ):
            with pytest.raises(ProviderKeyRejectedError):
                rp.litellm_response(streaming=False)

        mock_bind.assert_not_called()
        mock_managed.assert_not_called()

    @pytest.mark.parametrize(
        "exc_to_raise",
        [
            InvalidProviderKeyError("openai", "Invalid key format."),
            InvalidCustomModelKeyError("openai", "Invalid custom model key."),
        ],
    )
    def test_invalid_byok_and_custom_key_errors_never_fall_back_to_managed(
        self, tenant_scope, exc_to_raise
    ):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        rp = self._make_run_prompt(tenant_scope)

        with (
            managed_routing_port(port),
            patch.object(LiteLLMModelManager, "get_api_key", side_effect=exc_to_raise),
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_response.bind_managed_route"
            ) as mock_bind,
        ):
            with pytest.raises(type(exc_to_raise)):
                rp.litellm_response(streaming=False)

        mock_bind.assert_not_called()

    def test_model_route_unavailable_reraises_missing_provider_key_error(
        self, tenant_scope
    ):
        # Default port (self-hosted/OSS) -> bind_managed_route raises ModelRouteUnavailable
        rp = self._make_run_prompt(tenant_scope)
        with pytest.raises(MissingProviderKeyError) as exc_info:
            rp.litellm_response(streaming=False)
        assert exc_info.value.provider == "openai"

        # Active port that does NOT admit this model -> still MissingProviderKeyError
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {ANTHROPIC_CHAT_MODEL}}
        )
        with managed_routing_port(port):
            with pytest.raises(MissingProviderKeyError) as exc_info_2:
                rp.litellm_response(streaming=False)
        assert exc_info_2.value.provider == "openai"

    @pytest.mark.parametrize(
        "route_error",
        [
            InsufficientCreditError(required=10, available=0),
            ManagedRouteRefused("MANAGED_POLICY_DENIED", retryable=False),
        ],
    )
    def test_model_route_error_propagates_unchanged_without_fallback_or_auth_tracking(
        self, tenant_scope, route_error
    ):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        rp = self._make_run_prompt(tenant_scope)

        with (
            managed_routing_port(port),
            patch(
                "model_hub.services.model_route.managed_chat_completion",
                side_effect=route_error,
            ),
            patch("litellm.completion") as mock_litellm,
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_response.record_auth_failure"
            ) as mock_record_auth,
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_response.handle_api_error"
            ) as mock_handle_err,
        ):
            with pytest.raises(type(route_error)) as raised:
                rp.litellm_response(streaming=False)

        assert str(raised.value) == str(route_error)
        mock_litellm.assert_not_called()
        mock_record_auth.assert_not_called()
        mock_handle_err.assert_not_called()

    def test_streaming_model_route_error_sends_exact_message_and_preserves_type(
        self, tenant_scope
    ):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        ws_manager = MagicMock()
        ws_manager.is_streaming_stopped.return_value = False
        rp = self._make_run_prompt(tenant_scope, ws_manager=ws_manager)
        route_error = InsufficientCreditError(required=25, available=0)

        with (
            managed_routing_port(port),
            patch(
                "model_hub.services.model_route.managed_chat_completion",
                side_effect=route_error,
            ),
            patch("litellm.completion") as mock_litellm,
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_response.record_auth_failure"
            ) as mock_record_auth,
            patch(
                "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler.handle_api_error"
            ) as mock_handler_api_err,
        ):
            with pytest.raises(InsufficientCreditError) as raised:
                rp.litellm_response(
                    streaming=True,
                    template_id="tpl-err",
                    version="v1",
                    index=0,
                    max_index=1,
                )

        assert str(raised.value) == str(route_error)
        ws_manager.send_error_message.assert_called_once()
        assert ws_manager.send_error_message.call_args.kwargs["error"] == str(
            route_error
        )
        mock_litellm.assert_not_called()
        mock_record_auth.assert_not_called()
        mock_handler_api_err.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_async_streaming_model_route_error_sends_exact_message_and_preserves_type(
        self, tenant_scope
    ):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        ws_manager = AsyncMock()
        ws_manager.is_streaming_stopped.return_value = False
        rp = self._make_run_prompt(tenant_scope, ws_manager=ws_manager)
        route_error = ManagedRouteRefused("MANAGED_CREDIT_UNAVAILABLE", retryable=False)

        with (
            managed_routing_port(port),
            patch(
                "model_hub.services.model_route.managed_chat_completion_async",
                side_effect=route_error,
            ),
            patch("litellm.acompletion") as mock_litellm,
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_response.record_auth_failure"
            ) as mock_record_auth,
            patch(
                "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler.handle_api_error"
            ) as mock_handler_api_err,
        ):
            with pytest.raises(ManagedRouteRefused) as raised:
                await rp.litellm_response_async(
                    streaming=True,
                    template_id="tpl-async-err",
                    version="v1",
                    index=0,
                    max_index=1,
                )

        assert str(raised.value) == str(route_error)
        ws_manager.send_error_message.assert_awaited_once()
        assert ws_manager.send_error_message.call_args.kwargs["error"] == str(
            route_error
        )
        mock_litellm.assert_not_called()
        mock_record_auth.assert_not_called()
        mock_handler_api_err.assert_not_called()

    def test_llm_handler_managed_payload_never_calls_add_api_key(self, tenant_scope):
        port = MockGatewayManagedRouting(
            eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
        )
        with managed_routing_port(port):
            from model_hub.services.model_route import bind_managed_route

            binding = bind_managed_route(
                organization_id=tenant_scope.org.id,
                workspace_id=tenant_scope.ws.id,
                model_name=OPENAI_CHAT_MODEL,
                provider="openai",
                operation=OP_RUN_PROMPT,
                model_mode="chat",
            )
        ctx = ModelHandlerContext(
            model=OPENAI_CHAT_MODEL,
            messages=[{"role": "user", "content": "Hi"}],
            organization_id=str(tenant_scope.org.id),
            workspace_id=str(tenant_scope.ws.id),
            provider="openai",
            api_key=None,
            managed_route_binding=binding,
        )
        handler = LLMHandler(ctx)
        with patch(
            "agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.payload_builder.PayloadBuilder._add_api_key"
        ) as mock_add_key:
            payload = handler._build_payload()

        mock_add_key.assert_not_called()
        assert "api_key" not in payload
        assert "api_base" not in payload
        assert "custom_llm_provider" not in payload
        assert payload["model"] == OPENAI_CHAT_MODEL
        assert handler._should_route_through_org_gateway(payload) is False


@pytest.mark.django_db
def test_preview_run_prompt_column_allows_managed_model_without_byok(tenant_scope):
    from unittest.mock import MagicMock

    from model_hub.views.run_prompt import PreviewRunPromptColumnView

    dataset = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=tenant_scope.org.id,
        workspace_id=tenant_scope.ws.id,
    )
    row = SimpleNamespace(id=uuid.uuid4())
    request = SimpleNamespace(
        organization=tenant_scope.org,
        workspace=tenant_scope.ws,
        user=tenant_scope.user,
        validated_data={
            "dataset_id": str(dataset.id),
            "config": {
                "model": OPENAI_CHAT_MODEL,
                "messages": [{"role": "user", "content": "Hello"}],
                "output_format": "string",
                "run_prompt_config": {},
            },
            "row_indices": [0],
        },
    )

    orders_qs = MagicMock()
    orders_qs.values_list.return_value = [0]
    rows_qs = MagicMock()
    rows_qs.order_by.return_value = [row]
    dataset_qs = MagicMock()
    dataset_qs.first.return_value = dataset

    run_prompt_instance = MagicMock()
    run_prompt_instance.litellm_response.return_value = (
        "managed preview reply",
        {"metadata": {"usage": {"total_tokens": 12}, "cost": {}}},
    )

    fn = getattr(
        PreviewRunPromptColumnView.post,
        "__wrapped__",
        PreviewRunPromptColumnView.post,
    )
    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    with (
        managed_routing_port(port),
        patch(
            "model_hub.views.run_prompt.Row.objects.filter",
            side_effect=[orders_qs, rows_qs],
        ),
        patch(
            "model_hub.views.run_prompt.Dataset.objects.filter",
            return_value=dataset_qs,
        ),
        patch(
            "model_hub.views.run_prompt._resolve_tools_for_request",
            return_value=[],
        ),
        patch(
            "model_hub.views.run_prompt.populate_placeholders",
            return_value=[{"role": "user", "content": "Hello"}],
        ),
        patch(
            "model_hub.views.run_prompt.remove_empty_text_from_messages",
            side_effect=lambda msgs: msgs,
        ),
        patch(
            "model_hub.views.run_prompt.RunPrompt",
            return_value=run_prompt_instance,
        ),
    ):
        response = fn(PreviewRunPromptColumnView(), request)

    assert response.status_code == 200
    assert response.data["result"]["responses"] == ["managed preview reply"]


@pytest.mark.django_db
def test_run_prompt_sync_with_none_workspace_resolves_default_workspace_for_managed_route(
    tenant_scope,
):
    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    rp = RunPrompt(
        model=OPENAI_CHAT_MODEL,
        organization_id=tenant_scope.org.id,
        workspace_id=None,
        messages=[{"role": "user", "content": "Hello"}],
        output_format="string",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=256,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )
    captured: dict = {}

    def _fake_managed(binding, request):
        captured["binding"] = binding
        return _fake_completion("default ws reply")

    with (
        managed_routing_port(port),
        patch(
            "model_hub.services.model_route.managed_chat_completion",
            side_effect=_fake_managed,
        ),
        patch("litellm.completion") as mock_litellm,
    ):
        content, _ = rp.litellm_response(streaming=False)

    assert content == "default ws reply"
    mock_litellm.assert_not_called()
    assert captured["binding"].workspace_id == str(tenant_scope.ws.id)
    assert port.eligibility_calls[-1]["workspace_id"] == str(tenant_scope.ws.id)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_run_prompt_async_with_none_workspace_resolves_default_workspace_for_managed_route(
    tenant_scope,
):
    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    rp = RunPrompt(
        model=OPENAI_CHAT_MODEL,
        organization_id=tenant_scope.org.id,
        workspace_id=None,
        messages=[{"role": "user", "content": "Hello"}],
        output_format="string",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=256,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )
    captured: dict = {}

    async def _fake_managed_async(binding, request):
        captured["binding"] = binding
        return _fake_completion("default ws async reply")

    with (
        managed_routing_port(port),
        patch(
            "model_hub.services.model_route.managed_chat_completion_async",
            side_effect=_fake_managed_async,
        ),
        patch("litellm.acompletion") as mock_litellm,
    ):
        content, _ = await rp.litellm_response_async(streaming=False)

    assert content == "default ws async reply"
    mock_litellm.assert_not_called()
    assert captured["binding"].workspace_id == str(tenant_scope.ws.id)
    assert port.eligibility_calls[-1]["workspace_id"] == str(tenant_scope.ws.id)


@pytest.mark.django_db
def test_resolve_effective_workspace_id_respects_no_workspace_access_bound(
    tenant_scope,
):
    assert (
        LiteLLMModelManager.resolve_effective_workspace_id(tenant_scope.org.id, None)
        == tenant_scope.ws.id
    )
    with patch(
        "agentic_eval.core_evals.run_prompt.litellm_models.no_workspace_access_bound",
        return_value=True,
    ):
        assert (
            LiteLLMModelManager.resolve_effective_workspace_id(
                tenant_scope.org.id, None
            )
            is None
        )


@pytest.mark.django_db
def test_auth_rejected_threshold_keeps_single_transient_failure_available(tenant_scope):
    from model_hub.services.provider_key_auth import SHORT_CIRCUIT_THRESHOLD

    key = _create_api_key(
        tenant_scope.org,
        workspace=tenant_scope.ws,
        provider="openai",
        key="sk-transient-0001",
        auth_error_class="AuthenticationError",
        auth_failure_count=1,
        auth_failed_at=timezone.now(),
    )
    assert (
        LiteLLMModelManager.get_auth_rejected_providers(
            tenant_scope.org.id, workspace_id=tenant_scope.ws.id
        )
        == set()
    )
    resp = tenant_scope.client.get(MODELS_LIST_URL, {"name": OPENAI_CHAT_MODEL})
    assert resp.status_code == 200
    row = resp.json()["results"][0]
    assert row["is_available"] is True
    assert row["credential_mode"] == MODE_BYOK

    ApiKey.no_workspace_objects.filter(pk=key.pk).update(
        auth_failure_count=SHORT_CIRCUIT_THRESHOLD
    )
    assert LiteLLMModelManager.get_auth_rejected_providers(
        tenant_scope.org.id, workspace_id=tenant_scope.ws.id
    ) == {"openai"}
    resp_after = tenant_scope.client.get(MODELS_LIST_URL, {"name": OPENAI_CHAT_MODEL})
    assert resp_after.status_code == 200
    row_after = resp_after.json()["results"][0]
    assert row_after["is_available"] is False
    assert row_after["credential_mode"] == MODE_BYOK
    assert row_after["payer"] == PAYER_OWN_PROVIDER_KEY


@pytest.mark.django_db
def test_custom_openai_model_without_openai_key_leaves_builtin_models_managed(
    tenant_scope,
):
    CustomAIModel.no_workspace_objects.create(
        user_model_id="my-custom-only-openai",
        provider="openai",
        input_token_cost=0.001,
        output_token_cost=0.002,
        organization=tenant_scope.org,
        workspace=tenant_scope.ws,
        user=tenant_scope.user,
        key_config={"key": "sk-custom-only-0001"},
    )
    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    with managed_routing_port(port):
        custom_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": "my-custom-only-openai"}
        )
        builtin_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": OPENAI_CHAT_MODEL}
        )

    assert custom_resp.status_code == 200
    custom_row = custom_resp.json()["results"][0]
    assert custom_row["is_available"] is True
    assert custom_row["credential_mode"] == MODE_BYOK
    assert custom_row["payer"] == PAYER_OWN_PROVIDER_KEY

    assert builtin_resp.status_code == 200
    builtin_row = builtin_resp.json()["results"][0]
    assert builtin_row["is_available"] is True
    assert builtin_row["credential_mode"] == MODE_MANAGED
    assert builtin_row["payer"] == PAYER_FUTURE_AGI_CREDITS


@pytest.mark.django_db
def test_openrouter_slash_fallback_list_and_run_prompt_parity(tenant_scope):
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        openrouter_chat_model_names,
    )
    from model_hub.services.provider_key_auth import SHORT_CIRCUIT_THRESHOLD

    or_chat_names = openrouter_chat_model_names(AVAILABLE_MODELS)
    routable_slash_model = next(
        str(m["model_name"])
        for m in AVAILABLE_MODELS
        if isinstance(m, dict)
        and m.get("providers") != "openrouter"
        and m.get("mode") == "chat"
        and "/" in str(m.get("model_name") or "")
        and f"openrouter/{m['model_name']}" in or_chat_names
    )
    or_key = _create_api_key(
        tenant_scope.org,
        workspace=tenant_scope.ws,
        provider="openrouter",
        key="sk-or-healthy-0001",
    )
    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {routable_slash_model}}
    )
    with managed_routing_port(port):
        # Healthy OpenRouter key -> catalog-backed openrouter/<model> listed as
        # BYOK (not managed) with zero gateway eligibility calls.
        list_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": routable_slash_model}
        )
        assert list_resp.status_code == 200
        row = list_resp.json()["results"][0]
        assert row["is_available"] is True
        assert row["credential_mode"] == MODE_BYOK
        assert row["payer"] == PAYER_OWN_PROVIDER_KEY
        assert port.eligibility_calls == []

        opts_resp = tenant_scope.client.get(OPTIONS_URL)
        assert opts_resp.status_code == 200
        opts_models = {m["model_name"]: m for m in opts_resp.json()["result"]["models"]}
        assert opts_models[routable_slash_model]["is_available"] is True
        assert opts_models[routable_slash_model]["credential_mode"] == MODE_BYOK
        assert opts_models[routable_slash_model]["payer"] == PAYER_OWN_PROVIDER_KEY

        # RunPrompt executes via OpenRouter with resolved model name and provider.
        rp = RunPrompt(
            model=routable_slash_model,
            organization_id=tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            messages=[{"role": "user", "content": "Hello"}],
            output_format="string",
            temperature=0.7,
            frequency_penalty=0.0,
            presence_penalty=0.0,
            max_tokens=256,
            top_p=1.0,
            response_format=None,
            tool_choice=None,
            tools=None,
        )
        with (
            patch(
                "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler.LLMHandler._try_gateway_completion",
                return_value=None,
            ),
            patch(
                "litellm.completion",
                return_value=_fake_completion(
                    "or reply", model=f"openrouter/{routable_slash_model}"
                ),
            ) as mock_litellm,
        ):
            content, _ = rp.litellm_response(streaming=False)

        assert content == "or reply"
        mock_litellm.assert_called_once()
        sent_kwargs = mock_litellm.call_args.kwargs
        assert sent_kwargs["custom_llm_provider"] == "openrouter"
        assert sent_kwargs["model"] == f"openrouter/{routable_slash_model}"

        # Rejected OpenRouter key -> routable model stays unavailable BYOK.
        ApiKey.no_workspace_objects.filter(pk=or_key.pk).update(
            auth_error_class="AuthenticationError",
            auth_failure_count=SHORT_CIRCUIT_THRESHOLD,
            auth_failed_at=timezone.now(),
        )
        rej_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": routable_slash_model}
        )
        assert rej_resp.status_code == 200
        rej_row = rej_resp.json()["results"][0]
        assert rej_row["is_available"] is False
        assert rej_row["credential_mode"] == MODE_BYOK
        assert rej_row["payer"] == PAYER_OWN_PROVIDER_KEY


@pytest.mark.django_db
def test_byok_covered_model_list_skips_gateway_eligibility_http_calls(tenant_scope):
    _create_api_key(
        tenant_scope.org,
        workspace=tenant_scope.ws,
        provider="openai",
        key="sk-byok-skip-http-0001",
    )
    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    with managed_routing_port(port):
        resp = tenant_scope.client.get(MODELS_LIST_URL, {"name": OPENAI_CHAT_MODEL})

    assert resp.status_code == 200
    assert resp.json()["results"][0]["credential_mode"] == MODE_BYOK
    assert port.eligibility_calls == []


@pytest.mark.django_db
def test_managed_route_transient_unavailable_reraises_missing_provider_key_error(
    tenant_scope,
):
    from model_hub.services.model_route import ManagedRouteDenied

    rp = RunPrompt(
        model=OPENAI_CHAT_MODEL,
        organization_id=tenant_scope.org.id,
        workspace_id=tenant_scope.ws.id,
        messages=[{"role": "user", "content": "Hello"}],
        output_format="string",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=256,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )
    for code in ("MANAGED_ROUTE_UNAVAILABLE", "MANAGED_ROUTE_SCOPE_INVALID"):
        with patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.bind_managed_route",
            side_effect=ManagedRouteDenied(code, retryable=True),
        ):
            with pytest.raises(MissingProviderKeyError) as exc_info:
                rp.litellm_response(streaming=False)
            assert exc_info.value.provider == "openai"


@pytest.mark.django_db
def test_managed_request_omits_thinking_but_keeps_reasoning_effort(tenant_scope):
    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    rp = RunPrompt(
        model=OPENAI_CHAT_MODEL,
        organization_id=tenant_scope.org.id,
        workspace_id=tenant_scope.ws.id,
        messages=[{"role": "user", "content": "Think carefully"}],
        output_format="string",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=256,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
        run_prompt_config={
            "reasoning": {
                "dropdowns": {"reasoning_effort": "high"},
                "sliders": {"thinking_budget": 2048},
            }
        },
    )
    captured: dict = {}

    def _fake_managed(binding, request):
        captured["request"] = dict(request)
        return _fake_completion("reasoned reply")

    with (
        managed_routing_port(port),
        patch(
            "model_hub.services.model_route.managed_chat_completion",
            side_effect=_fake_managed,
        ),
    ):
        content, _ = rp.litellm_response(streaming=False)

    assert content == "reasoned reply"
    assert "thinking" not in captured["request"]
    assert captured["request"].get("reasoning_effort") == "high"


@pytest.mark.django_db
def test_managed_route_failure_normalizes_deferred_credit_refusal(tenant_scope):
    from model_hub.services.credit_ledger_port import ManagedCreditRefusal
    from model_hub.services.model_route import ModelRouteError

    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    rp = RunPrompt(
        model=OPENAI_CHAT_MODEL,
        organization_id=tenant_scope.org.id,
        workspace_id=tenant_scope.ws.id,
        messages=[{"role": "user", "content": "Hello"}],
        output_format="string",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=256,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )
    with (
        managed_routing_port(port),
        patch(
            "model_hub.services.model_route.managed_chat_completion",
            side_effect=ManagedCreditRefusal("credit_hold_failed"),
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.handle_api_error"
        ) as mock_handle_err,
    ):
        with pytest.raises(ModelRouteError):
            rp.litellm_response(streaming=False)

    mock_handle_err.assert_not_called()


@pytest.mark.django_db
def test_active_but_unusable_gateway_credential_never_falls_back_to_managed(
    tenant_scope,
):
    from agentcc.models.provider_credential import AgentccProviderCredential

    AgentccProviderCredential.no_workspace_objects.create(
        organization=tenant_scope.org,
        workspace=tenant_scope.ws,
        provider_name="openai",
        encrypted_credentials=b"not-valid-ciphertext",
        is_active=True,
        deleted=False,
    )
    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    with managed_routing_port(port):
        list_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": OPENAI_CHAT_MODEL}
        )
        assert list_resp.status_code == 200
        row = list_resp.json()["results"][0]
        assert row["is_available"] is False
        assert row["credential_mode"] == MODE_BYOK
        assert row["payer"] == PAYER_OWN_PROVIDER_KEY
        assert port.eligibility_calls == []

        rp = RunPrompt(
            model=OPENAI_CHAT_MODEL,
            organization_id=tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            messages=[{"role": "user", "content": "Hello"}],
            output_format="string",
            temperature=0.7,
            frequency_penalty=0.0,
            presence_penalty=0.0,
            max_tokens=256,
            top_p=1.0,
            response_format=None,
            tool_choice=None,
            tools=None,
        )
        with (
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_response.bind_managed_route"
            ) as mock_bind,
            patch(
                "model_hub.services.model_route.managed_chat_completion"
            ) as mock_managed,
        ):
            with pytest.raises(MissingProviderKeyError):
                rp.litellm_response(streaming=False)

        mock_bind.assert_not_called()
        mock_managed.assert_not_called()


@pytest.mark.django_db
def test_active_but_unusable_openrouter_gateway_credential_blocks_managed_fallback_for_slash_model(
    tenant_scope,
):
    from agentcc.models.provider_credential import AgentccProviderCredential
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        openrouter_chat_model_names,
    )

    or_chat_names = openrouter_chat_model_names(AVAILABLE_MODELS)
    routable_slash_model = next(
        str(m["model_name"])
        for m in AVAILABLE_MODELS
        if isinstance(m, dict)
        and m.get("providers") != "openrouter"
        and m.get("mode") == "chat"
        and "/" in str(m.get("model_name") or "")
        and f"openrouter/{m['model_name']}" in or_chat_names
    )
    non_routable_slash_model = "azure/gpt-4o"
    assert f"openrouter/{non_routable_slash_model}" not in or_chat_names

    AgentccProviderCredential.no_workspace_objects.create(
        organization=tenant_scope.org,
        workspace=tenant_scope.ws,
        provider_name="openrouter",
        encrypted_credentials=b"not-valid-ciphertext",
        is_active=True,
        deleted=False,
    )
    port = MockGatewayManagedRouting(
        eligible={
            str(tenant_scope.org.id): {
                routable_slash_model,
                non_routable_slash_model,
            }
        }
    )
    with managed_routing_port(port):
        # Catalog-backed OpenRouter slash model stays unavailable BYOK and never
        # falls back to managed credits.
        list_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": routable_slash_model}
        )
        assert list_resp.status_code == 200
        row = list_resp.json()["results"][0]
        assert row["is_available"] is False
        assert row["credential_mode"] == MODE_BYOK
        assert row["payer"] == PAYER_OWN_PROVIDER_KEY
        assert port.eligibility_calls == []

        rp = RunPrompt(
            model=routable_slash_model,
            organization_id=tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            messages=[{"role": "user", "content": "Hello"}],
            output_format="string",
            temperature=0.7,
            frequency_penalty=0.0,
            presence_penalty=0.0,
            max_tokens=256,
            top_p=1.0,
            response_format=None,
            tool_choice=None,
            tools=None,
        )
        with (
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_response.bind_managed_route"
            ) as mock_bind,
            patch(
                "model_hub.services.model_route.managed_chat_completion"
            ) as mock_managed,
        ):
            with pytest.raises(MissingProviderKeyError):
                rp.litellm_response(streaming=False)

        mock_bind.assert_not_called()
        mock_managed.assert_not_called()

        # A non-OpenRouter slash model (no openrouter/<name> catalog route) is
        # NOT blocked by the broken OpenRouter credential and still routes via
        # managed credits.
        azure_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"name": non_routable_slash_model}
        )
        assert azure_resp.status_code == 200
        azure_row = azure_resp.json()["results"][0]
        assert azure_row["is_available"] is True
        assert azure_row["credential_mode"] == MODE_MANAGED
        assert azure_row["payer"] == PAYER_FUTURE_AGI_CREDITS

        rp_azure = RunPrompt(
            model=non_routable_slash_model,
            organization_id=tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            messages=[{"role": "user", "content": "Hello"}],
            output_format="string",
            temperature=0.7,
            frequency_penalty=0.0,
            presence_penalty=0.0,
            max_tokens=256,
            top_p=1.0,
            response_format=None,
            tool_choice=None,
            tools=None,
        )
        with patch(
            "model_hub.services.model_route.managed_chat_completion",
            return_value=_fake_completion(
                "managed azure", model=non_routable_slash_model
            ),
        ) as mock_managed_azure:
            content, _ = rp_azure.litellm_response(streaming=False)

        assert content == "managed azure"
        mock_managed_azure.assert_called_once()


@pytest.mark.django_db
def test_openrouter_only_org_does_not_claim_non_openrouter_or_non_chat_slash_models(
    tenant_scope,
):
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        openrouter_chat_model_names,
    )

    or_chat_names = openrouter_chat_model_names(AVAILABLE_MODELS)
    routable_model = "deepseek/deepseek-v4.1-flash"
    assert f"openrouter/{routable_model}" in or_chat_names

    azure_model = "azure/gpt-4o"
    gemini_model = next(
        str(m["model_name"])
        for m in AVAILABLE_MODELS
        if isinstance(m, dict)
        and m.get("providers") == "gemini"
        and m.get("mode") == "chat"
        and f"openrouter/{m['model_name']}" not in or_chat_names
    )
    non_chat_slash_model = next(
        str(m["model_name"])
        for m in AVAILABLE_MODELS
        if isinstance(m, dict)
        and m.get("mode") != "chat"
        and "/" in str(m.get("model_name") or "")
        and not str(m.get("model_name") or "").startswith("openrouter/")
    )

    _create_api_key(
        tenant_scope.org,
        workspace=tenant_scope.ws,
        provider="openrouter",
        key="sk-or-only-org-0001",
    )

    # 1. LiteLLMModelListView (unfiltered page, ?search=, and ?name=)
    unfiltered_resp = tenant_scope.client.get(MODELS_LIST_URL)
    assert unfiltered_resp.status_code == 200
    for row in unfiltered_resp.json()["results"]:
        if (
            row["providers"] != "openrouter"
            and f"openrouter/{row['model_name']}" not in or_chat_names
        ):
            assert row["is_available"] is False, row
            assert row["credential_mode"] == MODE_UNAVAILABLE, row

    routable_search = tenant_scope.client.get(
        MODELS_LIST_URL, {"search": routable_model}
    )
    assert routable_search.status_code == 200
    routable_rows = {
        row["model_name"]: row for row in routable_search.json()["results"]
    }
    assert routable_rows[routable_model]["is_available"] is True
    assert routable_rows[routable_model]["credential_mode"] == MODE_BYOK
    assert routable_rows[routable_model]["payer"] == PAYER_OWN_PROVIDER_KEY

    for excluded_model in (azure_model, gemini_model, non_chat_slash_model):
        search_resp = tenant_scope.client.get(
            MODELS_LIST_URL, {"search": excluded_model}
        )
        assert search_resp.status_code == 200
        search_rows = {row["model_name"]: row for row in search_resp.json()["results"]}
        assert search_rows[excluded_model]["is_available"] is False
        assert search_rows[excluded_model]["credential_mode"] == MODE_UNAVAILABLE
        assert search_rows[excluded_model]["payer"] is None

        single_resp = tenant_scope.client.get(MODELS_LIST_URL, {"name": excluded_model})
        assert single_resp.status_code == 200
        single_row = single_resp.json()["results"][0]
        assert single_row["is_available"] is False
        assert single_row["credential_mode"] == MODE_UNAVAILABLE
        assert single_row["payer"] is None

    # 2. RetrieveRunPromptOptionsView
    opts_resp = tenant_scope.client.get(OPTIONS_URL)
    assert opts_resp.status_code == 200
    opts_by_name = {m["model_name"]: m for m in opts_resp.json()["result"]["models"]}
    assert opts_by_name[routable_model]["is_available"] is True
    assert opts_by_name[routable_model]["credential_mode"] == MODE_BYOK
    for excluded_model in (azure_model, gemini_model, non_chat_slash_model):
        assert opts_by_name[excluded_model]["is_available"] is False
        assert opts_by_name[excluded_model]["credential_mode"] == MODE_UNAVAILABLE

    # 3. LiteLLMModelManager.get_api_key runtime parity
    routable_mgr = LiteLLMModelManager(
        routable_model,
        organization_id=tenant_scope.org.id,
        workspace_id=tenant_scope.ws.id,
    )
    assert routable_mgr.get_api_key(tenant_scope.org.id, tenant_scope.ws.id) == (
        "sk-or-only-org-0001"
    )
    assert routable_mgr.credential_provider == "openrouter"
    assert routable_mgr.resolved_model_name == f"openrouter/{routable_model}"

    for excluded_model, expected_provider in (
        (azure_model, "azure"),
        (gemini_model, "gemini"),
        (non_chat_slash_model, None),
    ):
        mgr = LiteLLMModelManager(
            excluded_model,
            organization_id=tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
        )
        with pytest.raises(MissingProviderKeyError) as exc_info:
            mgr.get_api_key(tenant_scope.org.id, tenant_scope.ws.id)
        assert exc_info.value.provider != "openrouter"
        if expected_provider is not None:
            assert exc_info.value.provider == expected_provider


@pytest.mark.django_db
def test_healthy_google_gateway_credential_does_not_block_sibling_google_alias_managed_routing(
    tenant_scope,
):
    from agentcc.models.provider_credential import AgentccProviderCredential
    from integrations.services.credentials import CredentialManager
    from model_hub.services.gateway_provider_keys import (
        get_configured_gateway_provider_names,
        get_gateway_provider_names,
    )

    gemini_model = _pick_chat_model("gemini")
    vertex_model = _pick_chat_model("vertex_ai")
    cm = CredentialManager()

    # Case 1: Healthy `google` Gemini API key -> usable for `gemini` only,
    # MUST NOT block `vertex_ai` managed eligibility or execution.
    google_cred = AgentccProviderCredential.no_workspace_objects.create(
        organization=tenant_scope.org,
        workspace=tenant_scope.ws,
        provider_name="google",
        encrypted_credentials=cm.encrypt({"api_key": "test-google-gemini-key-0001"}),
        is_active=True,
        deleted=False,
    )
    assert get_gateway_provider_names(
        tenant_scope.org.id, workspace_id=tenant_scope.ws.id
    ) == {"gemini"}
    assert get_configured_gateway_provider_names(
        tenant_scope.org.id, workspace_id=tenant_scope.ws.id
    ) == {"gemini"}

    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {gemini_model, vertex_model}}
    )
    with managed_routing_port(port):
        v_resp = tenant_scope.client.get(MODELS_LIST_URL, {"name": vertex_model})
        assert v_resp.status_code == 200
        v_row = v_resp.json()["results"][0]
        assert v_row["is_available"] is True
        assert v_row["credential_mode"] == MODE_MANAGED
        assert v_row["payer"] == PAYER_FUTURE_AGI_CREDITS

        g_resp = tenant_scope.client.get(MODELS_LIST_URL, {"name": gemini_model})
        assert g_resp.status_code == 200
        g_row = g_resp.json()["results"][0]
        assert g_row["is_available"] is True
        assert g_row["credential_mode"] == MODE_BYOK
        assert g_row["payer"] == PAYER_OWN_PROVIDER_KEY

        rp_vertex = RunPrompt(
            model=vertex_model,
            organization_id=tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            messages=[{"role": "user", "content": "Hello"}],
            output_format="string",
            temperature=0.7,
            frequency_penalty=0.0,
            presence_penalty=0.0,
            max_tokens=256,
            top_p=1.0,
            response_format=None,
            tool_choice=None,
            tools=None,
        )
        with patch(
            "model_hub.services.model_route.managed_chat_completion",
            return_value=_fake_completion("managed vertex", model=vertex_model),
        ) as mock_managed_vertex:
            content, _ = rp_vertex.litellm_response(streaming=False)
        assert content == "managed vertex"
        mock_managed_vertex.assert_called_once()

    # Case 2: Healthy `google` Vertex service account -> usable for `vertex_ai`
    # only, MUST NOT block `gemini` managed eligibility or execution.
    google_cred.encrypted_credentials = cm.encrypt(
        {
            "service_account_json": {
                "type": "service_account",
                "project_id": "demo-project",
                "client_email": "svc@demo-project.iam.gserviceaccount.com",
                "private_key": "not-a-real-pem-placeholder",
            },
            "gcp_project": "demo-project",
            "gcp_location": "us-central1",
        }
    )
    google_cred.save(update_fields=["encrypted_credentials"])
    assert get_gateway_provider_names(
        tenant_scope.org.id, workspace_id=tenant_scope.ws.id
    ) == {"vertex_ai"}
    assert get_configured_gateway_provider_names(
        tenant_scope.org.id, workspace_id=tenant_scope.ws.id
    ) == {"vertex_ai"}

    with managed_routing_port(port):
        g_resp2 = tenant_scope.client.get(MODELS_LIST_URL, {"name": gemini_model})
        assert g_resp2.status_code == 200
        g_row2 = g_resp2.json()["results"][0]
        assert g_row2["is_available"] is True
        assert g_row2["credential_mode"] == MODE_MANAGED
        assert g_row2["payer"] == PAYER_FUTURE_AGI_CREDITS

        v_resp2 = tenant_scope.client.get(MODELS_LIST_URL, {"name": vertex_model})
        assert v_resp2.status_code == 200
        v_row2 = v_resp2.json()["results"][0]
        assert v_row2["is_available"] is True
        assert v_row2["credential_mode"] == MODE_BYOK
        assert v_row2["payer"] == PAYER_OWN_PROVIDER_KEY

        rp_gemini = RunPrompt(
            model=gemini_model,
            organization_id=tenant_scope.org.id,
            workspace_id=tenant_scope.ws.id,
            messages=[{"role": "user", "content": "Hello"}],
            output_format="string",
            temperature=0.7,
            frequency_penalty=0.0,
            presence_penalty=0.0,
            max_tokens=256,
            top_p=1.0,
            response_format=None,
            tool_choice=None,
            tools=None,
        )
        with patch(
            "model_hub.services.model_route.managed_chat_completion",
            return_value=_fake_completion("managed gemini", model=gemini_model),
        ) as mock_managed_gemini:
            content2, _ = rp_gemini.litellm_response(streaming=False)
        assert content2 == "managed gemini"
        mock_managed_gemini.assert_called_once()

    # Case 3: Corrupt/undecryptable `google` gateway row -> usable for ZERO
    # mapped providers, so it blocks BOTH `gemini` and `vertex_ai`.
    google_cred.encrypted_credentials = b"corrupt-ciphertext"
    google_cred.save(update_fields=["encrypted_credentials"])
    assert (
        get_gateway_provider_names(tenant_scope.org.id, workspace_id=tenant_scope.ws.id)
        == set()
    )
    assert get_configured_gateway_provider_names(
        tenant_scope.org.id, workspace_id=tenant_scope.ws.id
    ) == {"gemini", "vertex_ai"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_async_streaming_deferred_managed_route_failure_propagates_and_closes_stream(
    tenant_scope,
):
    from model_hub.services.credit_ledger_port import ManagedCreditRefusal
    from model_hub.services.model_route import ModelRouteError, managed_route_failure

    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {OPENAI_CHAT_MODEL}}
    )
    ws_manager = AsyncMock()
    ws_manager.is_streaming_stopped.return_value = False

    deferred_exc = ManagedCreditRefusal("credit_hold_failed")
    expected_error = managed_route_failure(deferred_exc)

    class _FailingAsyncStream:
        def __init__(self) -> None:
            self.yielded = False
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.yielded:
                self.yielded = True
                delta = SimpleNamespace(content="partial ", tool_calls=None)
                return SimpleNamespace(
                    choices=[SimpleNamespace(delta=delta, finish_reason=None)],
                    usage=None,
                )
            raise deferred_exc

        async def aclose(self) -> None:
            self.closed = True

    stream = _FailingAsyncStream()

    async def _fake_managed_async(_binding, _request):
        return stream

    rp = RunPrompt(
        model=OPENAI_CHAT_MODEL,
        organization_id=tenant_scope.org.id,
        workspace_id=tenant_scope.ws.id,
        messages=[{"role": "user", "content": "Hello"}],
        output_format="string",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=256,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
        ws_manager=ws_manager,
    )
    with (
        managed_routing_port(port),
        patch(
            "model_hub.services.model_route.managed_chat_completion_async",
            side_effect=_fake_managed_async,
        ),
        patch("litellm.acompletion") as mock_litellm,
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.record_auth_failure"
        ) as mock_record_auth,
        patch(
            "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler.handle_api_error"
        ) as mock_handler_api_err,
    ):
        with pytest.raises(ModelRouteError) as raised:
            await rp.litellm_response_async(
                streaming=True,
                template_id="tpl-async-deferred",
                version="v1",
                index=0,
                max_index=1,
            )

    assert str(raised.value) == str(expected_error)
    assert stream.yielded is True
    assert stream.closed is True
    ws_manager.send_error_message.assert_awaited_once()
    assert ws_manager.send_error_message.call_args.kwargs["error"] == str(
        expected_error
    )
    mock_litellm.assert_not_called()
    mock_record_auth.assert_not_called()
    mock_handler_api_err.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_run_prompt_passes_workspace_id_to_model_manager_for_workspace_openrouter_catalog(
    tenant_scope,
):
    from channels.db import sync_to_async

    from agentic_eval.core_evals.run_prompt.litellm_models import (
        openrouter_chat_model_names,
    )

    or_chat_names = openrouter_chat_model_names(AVAILABLE_MODELS)
    ws_discovered_model = next(
        str(m["model_name"])
        for m in AVAILABLE_MODELS
        if isinstance(m, dict)
        and m.get("providers") == "mistral"
        and m.get("mode") == "chat"
        and "/" in str(m.get("model_name") or "")
        and f"openrouter/{m['model_name']}" not in or_chat_names
    )

    await sync_to_async(_create_api_key)(
        tenant_scope.org,
        workspace=tenant_scope.ws,
        provider="openrouter",
        key="test-or-ws-catalog-0001",
    )

    seen_workspace_ids: list[object] = []

    def _fake_discovered_snapshot(
        organization_id, workspace_id=None, exclude_providers=None
    ):
        seen_workspace_ids.append(workspace_id)
        if str(workspace_id) == str(tenant_scope.ws.id):
            return (
                [
                    {
                        "model_name": f"openrouter/{ws_discovered_model}",
                        "providers": "openrouter",
                        "mode": "chat",
                    }
                ],
                set(),
            )
        return ([], set())

    port = MockGatewayManagedRouting(
        eligible={str(tenant_scope.org.id): {ws_discovered_model}}
    )
    rp = RunPrompt(
        model=ws_discovered_model,
        organization_id=tenant_scope.org.id,
        workspace_id=tenant_scope.ws.id,
        messages=[{"role": "user", "content": "Hello"}],
        output_format="string",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=256,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )
    with (
        managed_routing_port(port),
        patch(
            "model_hub.services.gateway_provider_keys.get_discovered_models_snapshot",
            side_effect=_fake_discovered_snapshot,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler.LLMHandler._try_gateway_completion",
            return_value=None,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler.LLMHandler._try_gateway_completion_async",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "litellm.completion",
            return_value=_fake_completion(
                "sync ws or reply", model=f"openrouter/{ws_discovered_model}"
            ),
        ) as mock_sync_litellm,
        patch(
            "litellm.acompletion",
            new=AsyncMock(
                return_value=_fake_completion(
                    "async ws or reply", model=f"openrouter/{ws_discovered_model}"
                )
            ),
        ) as mock_async_litellm,
        patch(
            "model_hub.services.model_route.managed_chat_completion"
        ) as mock_managed_sync,
        patch(
            "model_hub.services.model_route.managed_chat_completion_async"
        ) as mock_managed_async,
    ):
        sync_content, _ = await sync_to_async(rp.litellm_response)(streaming=False)
        async_content, _ = await rp.litellm_response_async(streaming=False)

    assert sync_content == "sync ws or reply"
    assert async_content == "async ws or reply"
    assert str(tenant_scope.ws.id) in [str(ws) for ws in seen_workspace_ids]
    assert len(seen_workspace_ids) >= 2
    assert all(str(ws) == str(tenant_scope.ws.id) for ws in seen_workspace_ids)
    assert mock_sync_litellm.call_args.kwargs["custom_llm_provider"] == "openrouter"
    assert (
        mock_sync_litellm.call_args.kwargs["model"]
        == f"openrouter/{ws_discovered_model}"
    )
    assert mock_async_litellm.call_args.kwargs["custom_llm_provider"] == "openrouter"
    assert (
        mock_async_litellm.call_args.kwargs["model"]
        == f"openrouter/{ws_discovered_model}"
    )
    mock_managed_sync.assert_not_called()
    mock_managed_async.assert_not_called()

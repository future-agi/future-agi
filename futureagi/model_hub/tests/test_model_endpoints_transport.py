"""Unit tests for model_hub.utils.model_endpoints transport/credential guards and model_key."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from model_hub.utils.model_endpoints import (
    INVALID_MODEL_CONFIGURATION,
    CustomModelConfigError,
    EndpointCallError,
    EndpointCallTimeout,
    ModelConfigurationRefused,
    _EndpointStream,
    audio_model_kwargs,
    calls_endpoint_url,
    capture_llm_messages,
    custom_endpoint_from_config,
    endpoint_call_error,
    endpoint_call_error_message,
    guard_litellm_kwargs,
    guarded_acompletion,
    guarded_completion,
    is_another_kind_of_google_credential,
    is_endpoint_error,
    is_google_credential_other_than_a_service_account_key,
    is_vertex_provider,
    normalize_custom_model_config,
    refuse_google_credential_other_than_a_service_account_key,
    refuse_submitted_config,
    refuse_vertex_call_without_a_service_account_key,
    refuse_vertex_model_sent_to_another_provider,
    sets_platform_identity_field,
    stored_config_sets_platform_identity_field,
    submitted_config_not_valid,
    tenant_endpoint_scope,
    whitelist_model_config,
    without_platform_identity_fields,
    without_platform_identity_fields_at_any_depth,
)
from model_hub.utils.model_key import (
    ADD_API_KEY_MESSAGE,
    ModelKeyMissing,
    model_key_missing,
    refuse_model_without_its_own_key,
)
from tfc.utils.ssrf_guard import EndpointBlocked, EndpointPolicy


class TestModelKeyHelpers:
    def test_non_keyed_provider_does_not_require_key(self):
        assert model_key_missing("anthropic", {}) is False
        refuse_model_without_its_own_key("anthropic", {})

    def test_openai_requires_key(self):
        assert model_key_missing("openai", {}) is True
        assert model_key_missing("openai", {"api_key": "   "}) is True
        assert model_key_missing("openai", {"api_key": "sk-test"}) is False
        assert model_key_missing("openai", {"key": ""}) is True
        assert model_key_missing("openai", {"key": "sk-test"}) is False
        with pytest.raises(ModelKeyMissing, match=ADD_API_KEY_MESSAGE):
            refuse_model_without_its_own_key("openai", {})

    def test_bedrock_requires_access_and_secret_keys(self):
        assert model_key_missing("bedrock", {"aws_access_key_id": "AKIA"}) is True
        assert (
            model_key_missing(
                "bedrock",
                {
                    "aws_access_key_id": "AKIA",
                    "aws_secret_access_key": "secret",
                },
            )
            is False
        )

    def test_azure_normalizes_api_key(self):
        assert model_key_missing("azure", {}) is True
        assert model_key_missing("azure", {"apiKey": "az-key"}) is False
        assert model_key_missing("azure_ai", {"api_key": "az-key"}) is False


class TestModelEndpointsConfigAndCredentials:
    def test_normalize_custom_model_config_strips_and_validates(self):
        cfg = normalize_custom_model_config(
            {
                "api_base": "https://models.example.com/v1/chat/completions",
                "headers": {"X-Custom": "ok", "Host": "evil.internal"},
                "api_key": "sk-123",
            }
        )
        assert cfg["api_base"] == "https://models.example.com/v1/chat/completions"
        assert "X-Custom" in cfg["headers"]
        assert "Host" not in cfg["headers"]

        endpoint = custom_endpoint_from_config(cfg)
        assert endpoint == (
            "https://models.example.com/v1/chat/completions",
            {"X-Custom": "ok"},
        )

    def test_normalize_custom_model_config_rejects_conflicting_or_bad_urls(self):
        with pytest.raises(CustomModelConfigError):
            normalize_custom_model_config({})
        with pytest.raises(CustomModelConfigError):
            normalize_custom_model_config(
                {
                    "api_base": "https://a.example.com",
                    "endpoint_url": "https://b.example.com",
                }
            )
        with pytest.raises(CustomModelConfigError):
            normalize_custom_model_config({"api_base": "ftp://a.example.com"})

    def test_platform_identity_field_stripping_preserves_dev_and_pr_fields(self):
        raw = {
            "api_key": "sk-1",
            "aws_role_name": "role",
            "aws_bedrock_runtime_endpoint": "https://internal",
            "vertex_ai_service_account_email": "sa@proj.iam.gserviceaccount.com",
            "nested": {"aws_external_id": "ext", "ok": 1},
        }
        assert sets_platform_identity_field(raw) is True
        assert stored_config_sets_platform_identity_field(raw) is True

        shallow = without_platform_identity_fields(raw)
        assert "aws_role_name" not in shallow
        assert "aws_bedrock_runtime_endpoint" not in shallow
        assert "vertex_ai_service_account_email" not in shallow
        assert shallow["api_key"] == "sk-1"

        deep = without_platform_identity_fields_at_any_depth(raw)
        assert "aws_external_id" not in deep["nested"]
        assert deep["nested"]["ok"] == 1

    def test_vertex_and_google_credential_guards(self):
        assert is_vertex_provider("vertex_ai") is True
        assert is_vertex_provider("openai") is False

        bad_sa = {"type": "external_account", "audience": "//iam.googleapis.com/..."}
        assert is_another_kind_of_google_credential(bad_sa) is True
        assert (
            is_google_credential_other_than_a_service_account_key("vertex_ai", bad_sa)
            is True
        )
        with pytest.raises(
            ModelConfigurationRefused, match=INVALID_MODEL_CONFIGURATION
        ):
            refuse_google_credential_other_than_a_service_account_key(
                "vertex_ai", bad_sa
            )

        with pytest.raises(ModelConfigurationRefused):
            refuse_vertex_call_without_a_service_account_key(
                "vertex_ai/gemini-2.0-flash", {}
            )

        with pytest.raises(ModelConfigurationRefused):
            refuse_vertex_model_sent_to_another_provider(
                "vertex_ai",
                {"model": "openai/gpt-4o"},
            )

        assert submitted_config_not_valid(
            {"api_key": "os.environ/SECRET"}, provider="openai"
        )
        with pytest.raises(ModelConfigurationRefused):
            refuse_submitted_config({"api_key": "os.environ/SECRET"}, provider="openai")

        cleaned = whitelist_model_config(
            "openai",
            {
                "key": "sk-ok",
                "api_base": "https://api.openai.com/v1",
                "api_key": "dropped",
                "extra": 1,
            },
        )
        assert cleaned["key"] == "sk-ok"
        assert cleaned["api_base"] == "https://api.openai.com/v1"
        assert "api_key" not in cleaned
        assert "extra" not in cleaned


class TestGuardedTransportAndStreams:
    def test_calls_endpoint_url_and_guard_litellm_kwargs(self):
        assert calls_endpoint_url({"api_base": "https://example.com/v1"}) is True
        assert calls_endpoint_url({"model": "gpt-4o"}) is False

        with patch(
            "model_hub.utils.model_endpoints.check_endpoint_url", return_value=None
        ):
            guarded = guard_litellm_kwargs(
                {
                    "model": "openai/gpt-4o",
                    "api_base": "https://models.example.com/v1",
                    "api_key": "sk-test",
                }
            )
            assert guarded["api_base"] == "https://models.example.com/v1"

    def test_endpoint_call_error_categorisation(self):
        blocked = EndpointBlocked("blocked")
        assert is_endpoint_error(blocked) is True
        err = endpoint_call_error(blocked)
        assert isinstance(err, EndpointCallError)
        assert endpoint_call_error_message(blocked)

        timeout_exc = httpx.ReadTimeout("timed out")
        timeout_err = endpoint_call_error(timeout_exc)
        assert isinstance(timeout_err, EndpointCallTimeout)

    def test_endpoint_stream_sync_iteration(self):
        def gen():
            yield {"chunk": 1}
            yield {"chunk": 2}

        stream = _EndpointStream(gen(), policy=EndpointPolicy.PUBLIC_ONLY)
        assert list(stream) == [{"chunk": 1}, {"chunk": 2}]

    @pytest.mark.asyncio
    async def test_endpoint_stream_async_iteration(self):
        async def agen():
            yield {"chunk": "a"}
            yield {"chunk": "b"}

        stream = _EndpointStream(agen(), policy=EndpointPolicy.PUBLIC_ONLY)
        out = [item async for item in stream]
        assert out == [{"chunk": "a"}, {"chunk": "b"}]

    def test_capture_llm_messages_and_audio_model_kwargs(self):
        with capture_llm_messages() as captured:
            assert isinstance(captured, dict)

        kwargs = audio_model_kwargs("openai/whisper-1", {"api_key": "sk-test"})
        assert kwargs["api_key"] == "sk-test"

    def test_guarded_completion_and_tenant_scope(self):
        fake_response = MagicMock(choices=[MagicMock(message=MagicMock(content="ok"))])
        with (
            tenant_endpoint_scope(EndpointPolicy.PUBLIC_ONLY),
            patch(
                "model_hub.utils.model_endpoints._completion",
                return_value=fake_response,
            ) as mock_comp,
        ):
            res = guarded_completion(
                model="openai/gpt-4o-mini",
                messages=[{"role": "user", "content": "hi"}],
                api_key="sk-test",
            )
            assert res is fake_response
            mock_comp.assert_called_once()

    @pytest.mark.asyncio
    async def test_guarded_acompletion(self):
        fake_response = MagicMock(choices=[MagicMock(message=MagicMock(content="ok"))])

        async def _fake_acomp(*args, **kwargs):
            return fake_response

        with patch(
            "model_hub.utils.model_endpoints._acompletion", side_effect=_fake_acomp
        ):
            res = await guarded_acompletion(
                model="openai/gpt-4o-mini",
                messages=[{"role": "user", "content": "hi"}],
                api_key="sk-test",
            )
            assert res is fake_response

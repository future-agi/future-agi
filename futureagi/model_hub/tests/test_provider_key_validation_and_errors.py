"""Tests for save-time provider API key probing and chained provider error classification."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import litellm
import pytest
import requests

from model_hub.utils.provider_key_probe import (
    KEY_FORBIDDEN_MESSAGE,
    KEY_MALFORMED_MESSAGE,
    KEY_REJECTED_MESSAGE,
    KEY_VERIFICATION_NOT_VERIFIED,
    ProviderKeyValidationError,
    should_validate_provider_keys_on_save,
    validate_provider_api_key,
)
from model_hub.utils.run_prompt_errors import classify_safe_provider_error


def _fake_resp(status_code: int, json_body=None):
    return SimpleNamespace(
        status_code=status_code,
        json=(lambda: json_body) if json_body is not None else (lambda: {}),
    )


def test_should_validate_provider_keys_honors_env_off_switch(monkeypatch, settings):
    settings.TESTING = False
    if hasattr(settings, "VALIDATE_PROVIDER_KEYS_ON_SAVE"):
        delattr(settings, "VALIDATE_PROVIDER_KEYS_ON_SAVE")

    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "false")
    assert should_validate_provider_keys_on_save() is False

    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "0")
    assert should_validate_provider_keys_on_save() is False

    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "true")
    assert should_validate_provider_keys_on_save() is True

    monkeypatch.delenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", raising=False)
    assert should_validate_provider_keys_on_save() is True


def test_validate_provider_api_key_rejects_invalid_and_accepts_valid(settings):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(200),
    ) as mock_get:
        validate_provider_api_key("openai", "valid-test-key-value")
        assert mock_get.call_args.kwargs["allow_redirects"] is False
        assert mock_get.call_args.args[0] == "https://api.openai.com/v1/models"

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(401),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("openai", "invalid-test-key-value")
        assert str(exc_info.value) == KEY_REJECTED_MESSAGE
        assert exc_info.value.code == "provider_authentication_failed"

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(403),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("anthropic", "forbidden-test-key-value")
        assert str(exc_info.value) == KEY_FORBIDDEN_MESSAGE

    # Google 400 API_KEY_INVALID payload must be treated as rejected.
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(
            400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}
        ),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("gemini", "bad-google-key")
        assert str(exc_info.value) == KEY_REJECTED_MESSAGE

    # Deepgram 403 indicates valid key lacking project:read scope.
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(403),
    ):
        validate_provider_api_key("deepgram", "valid-scoped-deepgram-key")

    # Network failure allows saving as explicitly "not_verified" instead of 400.
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        side_effect=requests.exceptions.Timeout("timed out"),
    ):
        assert (
            validate_provider_api_key("openrouter", "timeout-key-value")
            == KEY_VERIFICATION_NOT_VERIFIED
        )


def test_validate_provider_api_key_rejects_control_chars_and_skips_when_disabled(
    monkeypatch, settings
):
    with pytest.raises(ProviderKeyValidationError) as exc_info:
        validate_provider_api_key("openai", "bad\nheader-injection")
    assert str(exc_info.value) == KEY_MALFORMED_MESSAGE

    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = False
    with patch("model_hub.utils.provider_key_probe.requests.get") as mock_get:
        validate_provider_api_key("openai", "airgapped-key-value")
        mock_get.assert_not_called()


def test_classify_safe_provider_error_unwraps_chained_litellm_errors():
    inner_auth = litellm.AuthenticationError(
        message="Incorrect API key provided",
        llm_provider="openai",
        model="gpt-4o-mini",
    )
    try:
        try:
            raise inner_auth
        except Exception as exc:
            raise RuntimeError("wrapper failed") from exc
    except Exception as wrapped:
        msg = classify_safe_provider_error(wrapped)

    assert msg is not None
    assert "rejected the API key" in msg

    inner_rate = litellm.RateLimitError(
        message="Rate limit exceeded",
        llm_provider="anthropic",
        model="claude-3-5-sonnet",
    )
    try:
        try:
            raise inner_rate
        except Exception as exc:
            raise RuntimeError("outer wrapper") from exc
    except Exception as wrapped_rate:
        msg_rate = classify_safe_provider_error(wrapped_rate)

    assert msg_rate is not None
    assert "rate limit" in msg_rate.lower()

    # Arbitrary internal errors stay private (return None).
    assert classify_safe_provider_error(RuntimeError("internal db failure")) is None


def test_probe_reports_verified_vs_not_verified(monkeypatch):
    from model_hub.utils.provider_key_probe import (
        KEY_VERIFICATION_NOT_VERIFIED,
        KEY_VERIFICATION_VERIFIED,
        validate_provider_api_key,
    )

    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "true")
    monkeypatch.setattr(
        "model_hub.utils.provider_key_probe.requests.get",
        lambda *args, **kwargs: SimpleNamespace(status_code=200),
    )
    assert (
        validate_provider_api_key("openai", "sk-valid-test")
        == KEY_VERIFICATION_VERIFIED
    )
    # Unknown/custom provider without a read-only probe returns explicit not_verified.
    assert (
        validate_provider_api_key("custom_private_vllm", "sk-local-test")
        == KEY_VERIFICATION_NOT_VERIFIED
    )
    # Disabled save-time probing also reports not_verified.
    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "false")
    assert (
        validate_provider_api_key("openai", "sk-valid-test")
        == KEY_VERIFICATION_NOT_VERIFIED
    )


@pytest.mark.django_db
def test_get_run_status_returns_stored_per_index_provider_401_error(
    monkeypatch, api_client, user, organization, workspace
):
    from unittest.mock import MagicMock

    from model_hub.models.run_prompt import PromptTemplate, PromptVersion
    from model_hub.utils.run_prompt_errors import classify_safe_provider_error
    from model_hub.views.prompt_template import PromptTemplateViewSet

    template = PromptTemplate.objects.create(
        name="Provider 401 Error Status Test",
        organization=organization,
        workspace=workspace,
        created_by=user,
        variable_names={"topic": ["alpha"]},
    )
    execution = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
        prompt_config_snapshot={
            "messages": [{"role": "user", "content": "Hello {{topic}}"}],
            "model_configuration": {"model": "gpt-4o-mini"},
        },
        variable_names={"topic": ["alpha"]},
        output=[],
        metadata=[],
    )

    import litellm

    auth_err = litellm.AuthenticationError(
        message="Incorrect API key provided: sk-bad",
        llm_provider="openai",
        model="gpt-4o-mini",
    )
    expected_msg = classify_safe_provider_error(auth_err)
    assert expected_msg is not None

    # Simulate run() catching the 401 and persisting per-index error in execution.metadata
    # via the real error handler path.
    mock_run_prompt = MagicMock()
    mock_run_prompt.litellm_response.side_effect = auth_err
    monkeypatch.setattr(
        "model_hub.views.prompt_template.close_old_connections",
        lambda: None,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.RunPrompt",
        lambda *args, **kwargs: mock_run_prompt,
    )
    ws_manager = MagicMock()
    viewset = PromptTemplateViewSet()
    viewset.run(
        template=template,
        execution=execution,
        organization_id=organization.id,
        version_to_run="v1",
        is_run="prompt",
        is_sdk=True,
        run_index=None,
        workspace=workspace,
        ws_manager=ws_manager,
    )

    execution.refresh_from_db()
    assert isinstance(execution.metadata, list) and len(execution.metadata) == 1
    assert execution.metadata[0] == {"error": expected_msg}

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "is_active": True,
        },
    )
    api_client.force_authenticate(user=user)
    api_client.set_workspace(workspace)
    resp = api_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/",
        {"template_version": "v1"},
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert resp.status_code == 200, resp.content
    result = resp.json()["result"]
    assert result["error_message"] == expected_msg
    assert result["status"] == "failed"

    # Partial failure (1 succeeded + 1 failed) reports status="partial"
    execution.variable_names = {"topic": ["alpha", "beta"]}
    execution.output = ["Hello alpha", expected_msg]
    execution.metadata = [{}, {"error": expected_msg}]
    execution.save(update_fields=["variable_names", "output", "metadata"])
    template.variable_names = {"topic": ["alpha", "beta"]}
    template.save(update_fields=["variable_names"])

    resp_partial = api_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-run-status/",
        {"template_version": "v1"},
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert resp_partial.status_code == 200, resp_partial.content
    partial_result = resp_partial.json()["result"]
    assert partial_result["status"] == "partial"
    assert partial_result["error_message"] == expected_msg


@pytest.mark.django_db
def test_api_key_create_saves_unreachable_provider_as_not_verified(
    monkeypatch, api_client, user, organization, workspace
):
    """saving a key when the upstream provider probe times out returns
    200 with verification_status='not_verified' instead of rejecting with 400."""
    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "true")
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "is_active": True,
        },
    )
    api_client.force_authenticate(user=user)
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        side_effect=requests.exceptions.Timeout("upstream unreachable"),
    ):
        resp = api_client.post(
            "/model-hub/api-keys/",
            {"provider": "openai", "key": "test-unreachable-key-123"},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(organization.id),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert resp.status_code == 200, resp.content
    assert resp.json()["result"]["verification_status"] == KEY_VERIFICATION_NOT_VERIFIED

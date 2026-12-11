"""Unit tests for dynamic model picker catalog discovery, prompt error classification,
prompt actor context, dataset file import limits, and credential endpoint validation.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import litellm
import pandas as pd
import pytest

from model_hub.services import gateway_provider_keys
from model_hub.services.file_import_limits import (
    MAX_IMPORT_COLUMNS,
    check_import_shape,
    prepare_import_values,
)
from model_hub.services.prompt_actor import (
    NO_PERSON,
    acting_as,
    current_actor,
    current_actor_kind,
    events_suppressed,
    publishing,
    request_actor,
)
from model_hub.utils.custom_model_credentials import (
    _validated_aws_region,
    aws_credential_kwargs,
)
from model_hub.utils.model_endpoints import signs_in_only_at_googles_own_addresses
from model_hub.utils.run_prompt_errors import (
    RunPromptValidationError,
    classify_safe_provider_error,
    get_run_prompt_error_message,
)


@pytest.mark.unit
def test_gateway_provider_keys_discovers_authoritative_and_native_models():
    authoritative_openai = SimpleNamespace(
        id="cred-openai-live",
        provider_name="openai",
        models_catalog_authoritative=True,
        models_list=["gpt-live-a", "gpt-live-b"],
    )
    native_anthropic = SimpleNamespace(
        id="key-native-anth",
        provider="anthropic",
        config_json=json.dumps({"models_list": ["model-native-1"]}),
    )

    with (
        patch.object(
            gateway_provider_keys,
            "_active_gateway_credentials",
            return_value=[authoritative_openai],
        ),
        patch.object(
            gateway_provider_keys,
            "_active_model_hub_native_keys",
            return_value=[native_anthropic],
        ),
    ):
        entries, authoritative = gateway_provider_keys.get_discovered_models_snapshot(
            "org-1"
        )

    names = {e["model_name"] for e in entries}
    assert "gpt-live-a" in names
    assert "gpt-live-b" in names
    assert "model-native-1" in names
    assert "openai" in authoritative


@pytest.mark.unit
def test_gateway_provider_keys_respects_exclude_providers():
    cred = SimpleNamespace(
        id="cred-openai",
        provider_name="openai",
        models_catalog_authoritative=False,
        models_list=["gpt-excluded-test"],
    )
    with (
        patch.object(
            gateway_provider_keys,
            "_active_gateway_credentials",
            return_value=[cred],
        ),
        patch.object(
            gateway_provider_keys,
            "_active_model_hub_native_keys",
            return_value=[],
        ),
    ):
        entries, _ = gateway_provider_keys.get_discovered_models_snapshot(
            "org-1", exclude_providers=["openai"]
        )
    assert entries == []


@pytest.mark.unit
def test_run_prompt_errors_classifies_provider_exceptions_without_leaking_secrets():
    auth_err = litellm.AuthenticationError(
        message="sk-secret-value-123 invalid",
        llm_provider="openai",
        model="gpt-4o",
    )
    wrapped = RuntimeError("outer wrapper")
    wrapped.__cause__ = auth_err

    msg = get_run_prompt_error_message(wrapped)
    assert "sk-secret-value-123" not in msg
    assert "rejected the API key" in msg

    not_found = litellm.NotFoundError(
        message="model retired",
        llm_provider="openai",
        model="old-model",
    )
    assert "retired" in (classify_safe_provider_error(not_found) or "").lower()

    val_err = RunPromptValidationError("Template variable is missing.")
    assert (
        get_run_prompt_error_message(val_err, phase="local_validation")
        == "Template variable is missing."
    )
    assert "Template variable" not in get_run_prompt_error_message(val_err)


@pytest.mark.unit
def test_prompt_actor_context_and_event_suppression():
    user = SimpleNamespace(id="u-1", email="alice@example.com")
    assert publishing(True) is True
    with events_suppressed("seed"):
        assert publishing(True) is False
    assert publishing(True) is True

    with acting_as(user):
        assert current_actor() is user
        assert current_actor_kind() == "user"

    with acting_as(NO_PERSON):
        assert current_actor() is None
        assert current_actor_kind() == "system_key"

    sys_req = SimpleNamespace(user=user, org_api_key=SimpleNamespace(type="system"))
    assert request_actor(sys_req) is NO_PERSON
    normal_req = SimpleNamespace(user=user, org_api_key=None)
    assert request_actor(normal_req) is user


@pytest.mark.unit
def test_signs_in_only_at_googles_own_addresses():
    assert signs_in_only_at_googles_own_addresses(
        {
            "type": "service_account",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "universe_domain": "googleapis.com",
        }
    )
    assert signs_in_only_at_googles_own_addresses({"type": "service_account"})
    assert not signs_in_only_at_googles_own_addresses(
        {"token_uri": "https://evil.example.com/token"}
    )
    assert not signs_in_only_at_googles_own_addresses(
        {"universe_domain": "evil.googleapis.com"}
    )
    assert not signs_in_only_at_googles_own_addresses("not-a-dict")


@pytest.mark.unit
def test_validated_aws_region_and_credential_kwargs():
    assert _validated_aws_region("us-east-1") == "us-east-1"
    assert _validated_aws_region("us-gov-west-1") == "us-gov-west-1"
    with pytest.raises(ValueError, match="Invalid AWS region"):
        _validated_aws_region("us-east-1/../../evil")

    kwargs = aws_credential_kwargs(
        {"api_key": "dummy-token", "aws_region_name": "eu-central-1"},
        "bedrock",
    )
    assert kwargs == {"api_key": "dummy-token", "aws_region_name": "eu-central-1"}


@pytest.mark.unit
def test_file_import_limits_shape_and_value_normalization():
    df = pd.DataFrame({"a": ["x", "y"], "b": [1, 2]})
    check_import_shape(df)

    dup_df = pd.DataFrame([[1, 2]], columns=["dup", "dup"])
    with pytest.raises(ValueError, match="unique"):
        check_import_shape(dup_df)

    cols = [
        SimpleNamespace(name="a", data_type="text"),
        SimpleNamespace(name="b", data_type="text"),
    ]
    prepared = prepare_import_values(df, cols, set(), lambda v: str(v))
    assert prepared["a"] == {0: "x", 1: "y"}
    assert MAX_IMPORT_COLUMNS == 1000


@pytest.mark.unit
def test_model_endpoints_and_gateway_provider_keys_exports():
    from accounts.permissions import RefusesSupportSession, RequiresUserSignIn
    from integrations.permissions import CanManageIntegrations
    from integrations.temporal.activities import _unpack_upsert_result
    from integrations.views.slack import SlackInstallView
    from model_hub.services.gateway_provider_keys import (
        is_platform_secret_value,
        lookup_model_hub_provider_key,
    )
    from model_hub.utils.model_endpoints import (
        ModelConfigurationRefused,
        assert_model_config_endpoints_allowed,
        refuse_platform_values,
        refuse_platform_values_in_call,
    )

    assert callable(lookup_model_hub_provider_key)
    assert is_platform_secret_value(None) is False
    assert is_platform_secret_value("") is False

    refuse_platform_values({"api_key": "sk-literal-test"})
    with pytest.raises(ModelConfigurationRefused):
        refuse_platform_values({"api_key": "os.environ/OPENAI_API_KEY"})
    with pytest.raises(ModelConfigurationRefused):
        refuse_platform_values_in_call(
            {"api_key": "oidc/google", "messages": [{"content": "os.environ/FOO"}]}
        )
    assert callable(assert_model_config_endpoints_allowed)

    perms = set(SlackInstallView.permission_classes)
    assert RequiresUserSignIn in perms
    assert RefusesSupportSession in perms
    assert CanManageIntegrations in perms

    assert _unpack_upsert_result((True, 4, 2)) == (True, 4, 2, 4, 2, 0)
    assert _unpack_upsert_result((False, 4, 2)) == (False, 4, 2, 0, 0, 0)
    assert _unpack_upsert_result((False, 4, 2), is_backfill=True) == (
        False,
        4,
        2,
        4,
        2,
        0,
    )
    assert _unpack_upsert_result((True, 4, 2, 3, 1, SimpleNamespace(count=2))) == (
        True,
        4,
        2,
        3,
        1,
        2,
    )

"""Write schema and validation tests for provider credential limit fields."""

from types import SimpleNamespace

import pytest

from agentcc.serializers.provider_credential import (
    AgentccProviderCredentialCreateSerializer,
    AgentccProviderCredentialUpdateSerializer,
)
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet

LIMIT_FIELDS = ("default_timeout_seconds", "max_concurrent", "conn_pool_size")


@pytest.mark.parametrize(
    "serializer_cls",
    [
        AgentccProviderCredentialCreateSerializer,
        AgentccProviderCredentialUpdateSerializer,
    ],
)
def test_provider_credential_write_serializers_declare_non_negative_limits(
    serializer_cls,
):
    serializer = serializer_cls()
    for field_name in LIMIT_FIELDS:
        assert serializer.fields[field_name].min_value == 0


@pytest.mark.parametrize("field_name", LIMIT_FIELDS)
def test_provider_credential_write_serializers_reject_new_negative_limits(field_name):
    create_ser = AgentccProviderCredentialCreateSerializer(
        data={
            "provider_name": "openai",
            "credentials": {"api_key": "sk-test-key"},
            field_name: -1,
        }
    )
    assert not create_ser.is_valid()
    assert field_name in create_ser.errors

    instance = SimpleNamespace(
        provider_name="openai",
        api_format="openai",
        base_url="",
        default_timeout_seconds=60,
        max_concurrent=100,
        conn_pool_size=100,
    )
    update_ser = AgentccProviderCredentialUpdateSerializer(
        instance, data={field_name: -1}
    )
    assert not update_ser.is_valid()
    assert field_name in update_ser.errors


@pytest.mark.parametrize("field_name", LIMIT_FIELDS)
def test_update_serializer_still_allows_unchanged_stored_legacy_negative_limit(
    field_name,
):
    instance = SimpleNamespace(
        provider_name="openai",
        api_format="openai",
        base_url="",
        default_timeout_seconds=60,
        max_concurrent=100,
        conn_pool_size=100,
    )
    setattr(instance, field_name, -5)

    same_ser = AgentccProviderCredentialUpdateSerializer(
        instance, data={field_name: -5}
    )
    assert same_ser.is_valid(), same_ser.errors

    changed_ser = AgentccProviderCredentialUpdateSerializer(
        instance, data={field_name: -1}
    )
    assert not changed_ser.is_valid()
    assert field_name in changed_ser.errors


def test_viewset_write_actions_declare_write_request_body_schemas():
    create_overrides = getattr(
        AgentccProviderCredentialViewSet.create, "_swagger_auto_schema", {}
    )
    update_overrides = getattr(
        AgentccProviderCredentialViewSet.update, "_swagger_auto_schema", {}
    )
    partial_overrides = getattr(
        AgentccProviderCredentialViewSet.partial_update, "_swagger_auto_schema", {}
    )
    assert (
        create_overrides.get("request_body")
        is AgentccProviderCredentialCreateSerializer
    )
    assert (
        update_overrides.get("request_body")
        is AgentccProviderCredentialUpdateSerializer
    )
    assert (
        partial_overrides.get("request_body")
        is AgentccProviderCredentialUpdateSerializer
    )

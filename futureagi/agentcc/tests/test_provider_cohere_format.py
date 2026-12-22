"""Regression tests for Cohere /compatibility/v1 API format inference and validation."""

from types import SimpleNamespace

import pytest

from agentcc.serializers.provider_credential import (
    COHERE_COMPATIBILITY_FORMAT_ERROR,
    AgentccProviderCredentialCreateSerializer,
    AgentccProviderCredentialUpdateSerializer,
    _gateway_api_format,
    changes_destination,
)


def _row(**fields):
    values = {
        "provider_name": "cohere",
        "base_url": "https://api.cohere.com/compatibility/v1",
        "api_format": "",
        "extra_config": {},
    }
    values.update(fields)
    return SimpleNamespace(**values)


@pytest.mark.parametrize(
    ("provider_name", "base_url", "api_format", "expected"),
    [
        ("cohere", "https://api.cohere.com/compatibility/v1", "", "openai"),
        ("cohere", "https://api.cohere.com/compatibility/v1/", "", "openai"),
        ("cohere", "https://api.cohere.ai/compatibility/v1", "", "openai"),
        ("cohere", "https://proxy.example.com/cohere/compatibility/v1", "", "openai"),
        ("cohere", "https://api.cohere.com/compatibility/v1", "cohere", "openai"),
        ("cohere", "https://api.cohere.ai/compatibility/v1/", "cohere", "openai"),
        ("cohere", "https://api.cohere.com", "", "cohere"),
        ("cohere", "https://api.cohere.com/v2", "", "cohere"),
        ("cohere", "https://api.cohere.com", "cohere", "cohere"),
        ("cohere", "https://api.cohere.com/compatibility/v10", "", "cohere"),
    ],
)
def test_gateway_api_format_cohere_compatibility_urls(
    provider_name, base_url, api_format, expected
):
    row = _row(provider_name=provider_name, base_url=base_url, api_format=api_format)
    assert _gateway_api_format(row) == expected


def test_changes_destination_treats_cohere_compat_as_openai():
    compat_row = _row(
        provider_name="cohere",
        base_url="https://api.cohere.com/compatibility/v1",
        api_format="",
    )
    assert (
        changes_destination(compat_row, {"extra_config": {"api_path_prefix": "/v2"}})
        is True
    )

    native_row = _row(
        provider_name="cohere",
        base_url="https://api.cohere.com",
        api_format="",
    )
    assert (
        changes_destination(native_row, {"extra_config": {"api_path_prefix": "/v2"}})
        is False
    )


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.cohere.com/compatibility/v1",
        "https://api.cohere.ai/compatibility/v1/",
    ],
)
def test_create_serializer_rejects_cohere_format_with_compatibility_url(base_url):
    serializer = AgentccProviderCredentialCreateSerializer(
        data={
            "provider_name": "cohere",
            "base_url": base_url,
            "api_format": "cohere",
            "credentials": {"api_key": "cohere-test-key"},
        }
    )
    assert not serializer.is_valid()
    assert COHERE_COMPATIBILITY_FORMAT_ERROR in str(serializer.errors["api_format"])


def test_create_serializer_accepts_valid_cohere_combinations():
    compat = AgentccProviderCredentialCreateSerializer(
        data={
            "provider_name": "cohere",
            "base_url": "https://api.cohere.com/compatibility/v1",
            "api_format": "openai",
            "credentials": {"api_key": "cohere-test-key"},
        }
    )
    assert compat.is_valid(), compat.errors

    native = AgentccProviderCredentialCreateSerializer(
        data={
            "provider_name": "cohere",
            "base_url": "https://api.cohere.com",
            "api_format": "cohere",
            "credentials": {"api_key": "cohere-test-key"},
        }
    )
    assert native.is_valid(), native.errors


def test_update_serializer_rejects_mismatched_cohere_compat_and_allows_unrelated_edits():
    compat_instance = _row(
        provider_name="cohere",
        base_url="https://api.cohere.com/compatibility/v1",
        api_format="openai",
    )
    bad_format = AgentccProviderCredentialUpdateSerializer(
        instance=compat_instance,
        data={"api_format": "cohere"},
        partial=True,
    )
    assert not bad_format.is_valid()
    assert COHERE_COMPATIBILITY_FORMAT_ERROR in str(bad_format.errors["api_format"])

    native_instance = _row(
        provider_name="cohere",
        base_url="https://api.cohere.com",
        api_format="cohere",
    )
    bad_url = AgentccProviderCredentialUpdateSerializer(
        instance=native_instance,
        data={"base_url": "https://api.cohere.com/compatibility/v1"},
        partial=True,
    )
    assert not bad_url.is_valid()
    assert COHERE_COMPATIBILITY_FORMAT_ERROR in str(bad_url.errors["api_format"])

    fixed_together = AgentccProviderCredentialUpdateSerializer(
        instance=native_instance,
        data={
            "base_url": "https://api.cohere.com/compatibility/v1",
            "api_format": "openai",
        },
        partial=True,
    )
    assert fixed_together.is_valid(), fixed_together.errors

    # A legacy mismatched row can still update unrelated metadata without failing.
    legacy_instance = _row(
        provider_name="cohere",
        base_url="https://api.cohere.com/compatibility/v1",
        api_format="cohere",
    )
    unrelated_edit = AgentccProviderCredentialUpdateSerializer(
        instance=legacy_instance,
        data={"display_name": "Cohere Prod"},
        partial=True,
    )
    assert unrelated_edit.is_valid(), unrelated_edit.errors

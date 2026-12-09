"""Provider limit bounds (>= 1) on create, update, and legacy preservation."""

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from agentcc.serializers.provider_credential import (
    AgentccProviderCredentialCreateSerializer,
    AgentccProviderCredentialSerializer,
    AgentccProviderCredentialUpdateSerializer,
)
from agentcc.views.gateway import AgentccGatewayViewSet


class TestProviderCredentialSerializerLimits:
    @pytest.mark.parametrize(
        "field",
        ["default_timeout_seconds", "max_concurrent", "conn_pool_size"],
    )
    @pytest.mark.parametrize("bad_value", [0, -1, -5])
    def test_create_serializer_rejects_non_positive_limits(self, field, bad_value):
        serializer = AgentccProviderCredentialCreateSerializer(
            data={
                "provider_name": "openai",
                "credentials": {"api_key": "synthetic-key"},
                field: bad_value,
            }
        )
        assert not serializer.is_valid()
        assert field in serializer.errors

    @pytest.mark.parametrize(
        "field",
        ["default_timeout_seconds", "max_concurrent", "conn_pool_size"],
    )
    def test_create_serializer_accepts_one(self, field):
        serializer = AgentccProviderCredentialCreateSerializer(
            data={
                "provider_name": "openai",
                "credentials": {"api_key": "synthetic-key"},
                field: 1,
            }
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data[field] == 1

    @pytest.mark.parametrize(
        "field",
        ["default_timeout_seconds", "max_concurrent", "conn_pool_size"],
    )
    @pytest.mark.parametrize("bad_value", [0, -1])
    def test_update_serializer_rejects_non_positive_limits(self, field, bad_value):
        serializer = AgentccProviderCredentialUpdateSerializer(
            data={field: bad_value}
        )
        assert not serializer.is_valid()
        assert field in serializer.errors

    @pytest.mark.parametrize(
        "field",
        ["default_timeout_seconds", "max_concurrent", "conn_pool_size"],
    )
    def test_update_serializer_accepts_one(self, field):
        serializer = AgentccProviderCredentialUpdateSerializer(data={field: 1})
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data[field] == 1

    def test_read_serializer_stays_permissive_for_legacy_non_positive_values(self):
        instance = SimpleNamespace(
            id=uuid.uuid4(),
            provider_name="openai",
            display_name="OpenAI",
            base_url="",
            api_format="openai",
            models_list=["gpt-4o"],
            default_timeout_seconds=0,
            max_concurrent=-1,
            conn_pool_size=0,
            extra_config={},
            is_active=True,
            last_used_at=None,
            created_at=None,
            updated_at=None,
        )
        data = AgentccProviderCredentialSerializer(instance).data
        assert data["default_timeout_seconds"] == 0
        assert data["max_concurrent"] == -1
        assert data["conn_pool_size"] == 0


def _update_provider_request(config, *, provider="openai"):
    org = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4())
    user = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4(), email="admin@example.com")
    return SimpleNamespace(
        method="POST",
        data={"name": provider, "config": config},
        organization=org,
        user=user,
    )


class TestGatewayUpdateProviderLimits:
    @pytest.mark.parametrize(
        "bad_field,bad_value",
        [
            ("default_timeout", -5),
            ("default_timeout", 0),
            ("default_timeout_seconds", 0),
            ("max_concurrent", -1),
            ("conn_pool_size", 0),
            ("conn_pool_size", -2),
        ],
    )
    def test_update_provider_rejects_non_positive_limit_before_db_or_push(
        self, bad_field, bad_value
    ):
        view = AgentccGatewayViewSet()
        req = _update_provider_request(
            {
                "api_format": "openai",
                "base_url": "https://api.openai.com/v1",
                "models": ["gpt-4o"],
                bad_field: bad_value,
            }
        )

        with (
            patch.object(view, "_push_current_config") as push,
            patch("agentcc.views.gateway.transaction.atomic") as atomic,
        ):
            response = view.update_provider(req, pk="default")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "1" in str(response.data)
        atomic.assert_not_called()
        push.assert_not_called()

    def test_update_provider_preserves_legacy_non_positive_limits_when_omitted(self):
        view = AgentccGatewayViewSet()
        cred = SimpleNamespace(
            pk=uuid.uuid4(),
            provider_name="openai",
            display_name="OpenAI",
            base_url="https://api.openai.com/v1",
            api_format="openai",
            models_list=["gpt-4o"],
            default_timeout_seconds=0,
            max_concurrent=-1,
            conn_pool_size=0,
            extra_config={},
            encrypted_credentials=b"ciphertext",
            is_active=True,
            save=MagicMock(),
        )
        req = _update_provider_request(
            {
                "api_format": "openai",
                "base_url": "https://api.openai.com/v1",
                "models": ["gpt-4o", "gpt-4o-mini"],
            }
        )

        saved_base_qs = MagicMock()
        saved_base_qs.values_list.return_value.first.return_value = cred.base_url

        select_qs = MagicMock()
        select_qs.get.return_value = cred

        @contextmanager
        def fake_atomic():
            yield

        with (
            patch(
                "agentcc.views.gateway.AgentccProviderCredential.no_workspace_objects.filter",
                return_value=saved_base_qs,
            ),
            patch(
                "agentcc.views.gateway.AgentccProviderCredential.no_workspace_objects.select_for_update",
                return_value=select_qs,
            ),
            patch("agentcc.views.gateway.transaction.atomic", fake_atomic),
            patch("agentcc.views.gateway.lock_org"),
            patch(
                "integrations.services.credentials.CredentialManager.decrypt",
                return_value={"api_key": "synthetic-key"},
            ),
            patch(
                "agentcc.views.gateway.public_provider_models",
                return_value={"models": ["gpt-4o"]},
            ),
            patch(
                "agentcc.views.gateway.ensure_provider_base_url_allowed",
            ),
            patch.object(view, "_push_current_config", return_value=True),
        ):
            response = view.update_provider(req, pk="default")

        assert response.status_code == status.HTTP_200_OK, response.data
        assert cred.default_timeout_seconds == 0
        assert cred.max_concurrent == -1
        assert cred.conn_pool_size == 0
        cred.save.assert_called_once()

    def test_update_provider_keeps_default_when_omitted_on_positive_row(self):
        view = AgentccGatewayViewSet()
        cred = SimpleNamespace(
            pk=uuid.uuid4(),
            provider_name="openai",
            display_name="OpenAI",
            base_url="https://api.openai.com/v1",
            api_format="openai",
            models_list=["gpt-4o"],
            default_timeout_seconds=45,
            max_concurrent=50,
            conn_pool_size=25,
            extra_config={},
            encrypted_credentials=b"ciphertext",
            is_active=True,
            save=MagicMock(),
        )
        req = _update_provider_request(
            {
                "api_format": "openai",
                "base_url": "https://api.openai.com/v1",
                "models": ["gpt-4o"],
            }
        )

        saved_base_qs = MagicMock()
        saved_base_qs.values_list.return_value.first.return_value = cred.base_url

        select_qs = MagicMock()
        select_qs.get.return_value = cred

        @contextmanager
        def fake_atomic():
            yield

        with (
            patch(
                "agentcc.views.gateway.AgentccProviderCredential.no_workspace_objects.filter",
                return_value=saved_base_qs,
            ),
            patch(
                "agentcc.views.gateway.AgentccProviderCredential.no_workspace_objects.select_for_update",
                return_value=select_qs,
            ),
            patch("agentcc.views.gateway.transaction.atomic", fake_atomic),
            patch("agentcc.views.gateway.lock_org"),
            patch(
                "integrations.services.credentials.CredentialManager.decrypt",
                return_value={"api_key": "synthetic-key"},
            ),
            patch(
                "agentcc.views.gateway.public_provider_models",
                return_value={"models": ["gpt-4o"]},
            ),
            patch("agentcc.views.gateway.ensure_provider_base_url_allowed"),
            patch.object(view, "_push_current_config", return_value=True),
        ):
            response = view.update_provider(req, pk="default")

        assert response.status_code == status.HTTP_200_OK, response.data
        assert cred.default_timeout_seconds == 60
        assert cred.max_concurrent == 100
        assert cred.conn_pool_size == 100

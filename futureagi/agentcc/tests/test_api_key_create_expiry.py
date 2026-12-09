"""Optional expires_at support on API key creation."""

import uuid
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.utils import timezone
from rest_framework import status

from agentcc.serializers.api_key import AgentccAPIKeyCreateSerializer
from agentcc.views.api_key import AgentccAPIKeyViewSet


def _make_request(payload):
    org = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4())
    user = SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        email="owner@example.com",
        is_active=True,
    )
    workspace = SimpleNamespace(id=uuid.uuid4())
    return SimpleNamespace(
        data=payload,
        organization=org,
        user=user,
        workspace=workspace,
        credential_provenance="interactive_session",
    )


class TestAPIKeyCreateSerializerExpiry:
    def test_accepts_future_expires_at(self):
        future = timezone.now() + timedelta(days=7)
        serializer = AgentccAPIKeyCreateSerializer(
            data={"name": "deploy-key", "expires_at": future.isoformat()}
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["expires_at"] == future

    def test_rejects_past_expires_at(self):
        past = timezone.now() - timedelta(minutes=5)
        serializer = AgentccAPIKeyCreateSerializer(
            data={"name": "deploy-key", "expires_at": past.isoformat()}
        )
        assert not serializer.is_valid()
        assert "expires_at" in serializer.errors

    def test_accepts_null_and_omitted_expires_at(self):
        s_omitted = AgentccAPIKeyCreateSerializer(data={"name": "deploy-key"})
        assert s_omitted.is_valid(), s_omitted.errors
        assert "expires_at" not in s_omitted.validated_data

        s_null = AgentccAPIKeyCreateSerializer(
            data={"name": "deploy-key", "expires_at": None}
        )
        assert s_null.is_valid(), s_null.errors
        assert s_null.validated_data["expires_at"] is None


class TestAPIKeyCreateViewExpiry:
    def test_persists_future_expires_at_inside_issuance_before_commit(self):
        future = timezone.now() + timedelta(days=14)
        events = []

        api_key = SimpleNamespace(
            pk=uuid.uuid4(),
            gateway_key_id="key_test",
            name="release-key",
            expires_at=None,
        )

        def save(*, using=None, update_fields=None):
            events.append(("save", using, tuple(update_fields or ()), api_key.expires_at))

        api_key.save = save

        class FakeIssuance:
            using = "default"
            provisioned = True
            before_import = None

            def provision_key(self, **kwargs):
                events.append(("provision_key", kwargs["name"]))
                return api_key, "issued-key-value"

        @contextmanager
        def fake_tx():
            issuance = FakeIssuance()
            yield issuance
            events.append(("after_commit", api_key.expires_at))

        view = AgentccAPIKeyViewSet()
        req = _make_request({"name": "release-key", "expires_at": future.isoformat()})

        with (
            patch("accounts.api_key_policy.require_personal_key_session"),
            patch("agentcc.views.api_key.key_creation_transaction", fake_tx),
            patch("agentcc.views.api_key.record_key_event"),
            patch("agentcc.views.api_key.ensure_first_org_config"),
            patch(
                "agentcc.views.api_key.AgentccAPIKeySerializer",
                side_effect=lambda obj: SimpleNamespace(
                    data={
                        "id": str(obj.pk),
                        "name": obj.name,
                        "expires_at": obj.expires_at.isoformat() if obj.expires_at else None,
                    }
                ),
            ),
        ):
            response = view.create(req)

        assert response.status_code == status.HTTP_201_CREATED, response.data
        assert response.data["result"]["expires_at"] == future.isoformat()
        assert api_key.expires_at == future
        assert events == [
            ("provision_key", "release-key"),
            ("save", "default", ("expires_at", "updated_at"), future),
            ("after_commit", future),
        ]

    def test_rejects_past_expires_at_with_400(self):
        past = timezone.now() - timedelta(hours=1)
        view = AgentccAPIKeyViewSet()
        req = _make_request({"name": "release-key", "expires_at": past.isoformat()})

        with (
            patch("accounts.api_key_policy.require_personal_key_session"),
            patch("agentcc.views.api_key.key_creation_transaction") as tx,
        ):
            response = view.create(req)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        tx.assert_not_called()

    def test_refuses_expires_at_combined_with_revoke_rotated_key(self):
        future = timezone.now() + timedelta(days=7)
        view = AgentccAPIKeyViewSet()
        req = _make_request(
            {
                "name": "rotated-key",
                "rotates_key_id": str(uuid.uuid4()),
                "revoke_rotated_key": True,
                "expires_at": future.isoformat(),
            }
        )

        with (
            patch("accounts.api_key_policy.require_personal_key_session"),
            patch("agentcc.views.api_key.key_creation_transaction") as tx,
        ):
            response = view.create(req)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        tx.assert_not_called()

    def test_refuses_null_expires_at_combined_with_revoke_rotated_key(self):
        view = AgentccAPIKeyViewSet()
        req = _make_request(
            {
                "name": "rotated-key",
                "rotates_key_id": str(uuid.uuid4()),
                "revoke_rotated_key": True,
                "expires_at": None,
            }
        )

        with (
            patch("accounts.api_key_policy.require_personal_key_session"),
            patch("agentcc.views.api_key.key_creation_transaction") as tx,
        ):
            response = view.create(req)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        tx.assert_not_called()

    def test_omitted_expires_at_does_not_call_extra_save(self):
        api_key = SimpleNamespace(
            pk=uuid.uuid4(),
            gateway_key_id="key_test",
            name="plain-key",
            expires_at=None,
            save=MagicMock(),
        )

        class FakeIssuance:
            using = "default"
            provisioned = True
            before_import = None

            def provision_key(self, **kwargs):
                return api_key, "issued-key-value"

        @contextmanager
        def fake_tx():
            yield FakeIssuance()

        view = AgentccAPIKeyViewSet()
        req = _make_request({"name": "plain-key"})

        with (
            patch("accounts.api_key_policy.require_personal_key_session"),
            patch("agentcc.views.api_key.key_creation_transaction", fake_tx),
            patch("agentcc.views.api_key.record_key_event"),
            patch("agentcc.views.api_key.ensure_first_org_config"),
            patch(
                "agentcc.views.api_key.AgentccAPIKeySerializer",
                side_effect=lambda obj: SimpleNamespace(
                    data={"id": str(obj.pk), "name": obj.name, "expires_at": None}
                ),
            ),
        ):
            response = view.create(req)

        assert response.status_code == status.HTTP_201_CREATED
        api_key.save.assert_not_called()

"""Batch get and cancel are limited to the submitter and org Owner/Admin."""

import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from agentcc.views.gateway import AgentccGatewayViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

GATEWAY = "/agentcc/gateways/default"
ORG = "org-a"


def _make_user(organization, role, level):
    user = User.objects.create_user(
        email=f"batch-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Batch User",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return user


@pytest.fixture
def store():
    return {}


@pytest.fixture
def gateway(store):
    client = MagicMock()
    client.submit_batch.return_value = {"batch_id": "b-1"}
    client.get_batch.return_value = {"batch_id": "b-1"}
    client.cancel_batch.return_value = {"batch_id": "b-1"}

    def fake_get(key, default=None):
        return store.get(key, default)

    def fake_set(key, value, timeout=None):
        store[key] = value

    fake_cache = MagicMock()
    fake_cache.get.side_effect = fake_get
    fake_cache.set.side_effect = fake_set
    with (
        patch("agentcc.views.gateway.get_gateway_client", return_value=client),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value=ORG),
        patch("agentcc.views.gateway.cache", fake_cache),
    ):
        yield client


@pytest.fixture
def member(organization):
    return _make_user(organization, OrganizationRoles.MEMBER, Level.MEMBER)


@pytest.fixture
def other_member(organization):
    return _make_user(organization, OrganizationRoles.MEMBER, Level.MEMBER)


@pytest.fixture
def admin(organization):
    return _make_user(organization, OrganizationRoles.ADMIN, Level.ADMIN)


def _submit(client, user):
    client.force_authenticate(user=user)
    response = client.post(
        f"{GATEWAY}/submit-batch/", {"requests": [{"model": "m"}]}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK


def _get(client, user, batch_id="b-1"):
    client.force_authenticate(user=user)
    return client.get(f"{GATEWAY}/get-batch/?batch_id={batch_id}")


def _cancel(client, user, batch_id="b-1"):
    client.force_authenticate(user=user)
    return client.post(
        f"{GATEWAY}/cancel-batch/", {"batch_id": batch_id}, format="json"
    )


@pytest.mark.integration
@pytest.mark.api
class TestBatchScope:
    def test_submitter_can_get_and_cancel(self, auth_client, gateway, member):
        _submit(auth_client, member)
        assert _get(auth_client, member).status_code == status.HTTP_200_OK
        assert _cancel(auth_client, member).status_code == status.HTTP_200_OK
        gateway.get_batch.assert_called_once_with("b-1", owner=ORG)
        gateway.cancel_batch.assert_called_once_with("b-1", owner=ORG)

    def test_other_member_gets_the_unknown_id_404(
        self, auth_client, gateway, member, other_member
    ):
        _submit(auth_client, member)
        unknown = _get(auth_client, other_member, batch_id="never-submitted")
        got = _get(auth_client, other_member)
        cancelled = _cancel(auth_client, other_member)
        assert got.status_code == cancelled.status_code == status.HTTP_404_NOT_FOUND
        assert got.json() == unknown.json()
        gateway.get_batch.assert_not_called()
        gateway.cancel_batch.assert_not_called()

    def test_admin_can_get_and_cancel_any_batch(
        self, auth_client, gateway, member, admin
    ):
        _submit(auth_client, member)
        assert _get(auth_client, admin).status_code == status.HTTP_200_OK
        assert _cancel(auth_client, admin).status_code == status.HTTP_200_OK

    def test_owner_can_get_and_cancel_any_batch(
        self, auth_client, gateway, member, user
    ):
        _submit(auth_client, member)
        assert _get(auth_client, user).status_code == status.HTTP_200_OK
        assert _cancel(auth_client, user).status_code == status.HTTP_200_OK

    def test_batch_without_submitter_is_admin_only(
        self, auth_client, gateway, store, member, admin
    ):
        store["agentcc_batch:b-1"] = ORG
        assert _get(auth_client, member).status_code == status.HTTP_404_NOT_FOUND
        assert _cancel(auth_client, member).status_code == status.HTTP_404_NOT_FOUND
        gateway.get_batch.assert_not_called()
        gateway.cancel_batch.assert_not_called()
        assert _get(auth_client, admin).status_code == status.HTTP_200_OK
        assert _cancel(auth_client, admin).status_code == status.HTTP_200_OK

    def test_submit_records_the_submitter(self, auth_client, gateway, store, member):
        _submit(auth_client, member)
        assert store["agentcc_batch:b-1"] == ORG
        assert store["agentcc_batch_user:b-1"] == str(member.id)

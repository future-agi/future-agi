"""Batch get is limited to the submitter and org Owner/Admin; cancel to org Owner/Admin.

Batch submission is off on this console, so these tests turn it on
(console_batch_submission_available) to record a batch and its submitter.
"""

import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from agentcc.views.gateway import BATCH_CANCEL_ADMIN, AgentccGatewayViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

GATEWAY = "/agentcc/gateways/default"
ORG = "org-a"
# A batch ID of the form the gateway issues: batch- and 12 lowercase hex digits.
BATCH = "batch-0123456789ab"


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
def org_gateway(store):
    """Gateway client and cache fakes; the request's own organization is used."""
    client = MagicMock()
    client.submit_batch.return_value = {"batch_id": BATCH}
    client.get_batch.return_value = {"batch_id": BATCH}
    client.cancel_batch.return_value = {"batch_id": BATCH}

    def fake_get(key, default=None):
        return store.get(key, default)

    def fake_set(key, value, timeout=None):
        store[key] = value

    fake_cache = MagicMock()
    fake_cache.get.side_effect = fake_get
    fake_cache.set.side_effect = fake_set
    with (
        patch("agentcc.views.gateway.get_gateway_client", return_value=client),
        patch("agentcc.views.gateway.cache", fake_cache),
        patch(
            "agentcc.views.gateway.console_batch_submission_available",
            return_value=True,
        ),
    ):
        yield client


@pytest.fixture
def gateway(org_gateway):
    with patch.object(AgentccGatewayViewSet, "_current_org_id", return_value=ORG):
        yield org_gateway


@pytest.fixture
def member(organization):
    return _make_user(organization, OrganizationRoles.MEMBER, Level.MEMBER)


@pytest.fixture
def other_member(organization):
    return _make_user(organization, OrganizationRoles.MEMBER, Level.MEMBER)


@pytest.fixture
def admin(organization):
    return _make_user(organization, OrganizationRoles.ADMIN, Level.ADMIN)


@pytest.fixture
def viewer(organization):
    return _make_user(organization, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER)


@pytest.fixture
def admin_key(organization, workspace, admin):
    """An org Admin's API key, bound to one workspace of the organization."""
    return OrgApiKey.no_workspace_objects.create(
        name="Batch bound key",
        organization=organization,
        workspace=workspace,
        type="user",
        user=admin,
    )


def _key_client(key):
    """A client that authenticates with ``key``'s pair, as the REST API does.

    Use it with no user: forcing one, even None, drops the pair.
    """
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _submit(client, user=None):
    if user is not None:
        client.force_authenticate(user=user)
    response = client.post(
        f"{GATEWAY}/submit-batch/", {"requests": [{"model": "m"}]}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK


def _get(client, user=None, batch_id=BATCH):
    if user is not None:
        client.force_authenticate(user=user)
    return client.get(f"{GATEWAY}/get-batch/?batch_id={batch_id}")


def _cancel(client, user=None, batch_id=BATCH):
    if user is not None:
        client.force_authenticate(user=user)
    return client.post(
        f"{GATEWAY}/cancel-batch/", {"batch_id": batch_id}, format="json"
    )


@pytest.mark.integration
@pytest.mark.api
class TestBatchScope:
    def test_submitter_can_get_and_only_an_admin_can_cancel(
        self, auth_client, gateway, member
    ):
        _submit(auth_client, member)
        assert _get(auth_client, member).status_code == status.HTTP_200_OK
        cancelled = _cancel(auth_client, member)
        assert cancelled.status_code == status.HTTP_403_FORBIDDEN
        assert cancelled.json()["message"] == BATCH_CANCEL_ADMIN
        gateway.get_batch.assert_called_once_with(BATCH, org_id=ORG)
        gateway.cancel_batch.assert_not_called()

    def test_other_member_gets_the_unknown_id_404(
        self, auth_client, gateway, member, other_member
    ):
        _submit(auth_client, member)
        unknown = _get(auth_client, other_member, batch_id="never-submitted")
        got = _get(auth_client, other_member)
        cancelled = _cancel(auth_client, other_member)
        assert got.status_code == status.HTTP_404_NOT_FOUND
        assert cancelled.status_code == status.HTTP_403_FORBIDDEN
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
        store[f"agentcc_batch:{BATCH}"] = ORG
        assert _get(auth_client, member).status_code == status.HTTP_404_NOT_FOUND
        assert _cancel(auth_client, member).status_code == status.HTTP_403_FORBIDDEN
        gateway.get_batch.assert_not_called()
        gateway.cancel_batch.assert_not_called()
        assert _get(auth_client, admin).status_code == status.HTTP_200_OK
        assert _cancel(auth_client, admin).status_code == status.HTTP_200_OK

    def test_submit_records_the_submitter(self, auth_client, gateway, store, member):
        _submit(auth_client, member)
        assert store[f"agentcc_batch:{BATCH}"] == ORG
        assert store[f"agentcc_batch_user:{BATCH}"] == str(member.id)

    def test_viewer_who_did_not_submit_gets_the_unknown_id_404(
        self, auth_client, gateway, member, viewer
    ):
        _submit(auth_client, member)
        unknown = _get(auth_client, viewer, batch_id="never-submitted")
        got = _get(auth_client, viewer)
        cancelled = _cancel(auth_client, viewer)
        assert got.status_code == status.HTTP_404_NOT_FOUND
        assert cancelled.status_code == status.HTTP_403_FORBIDDEN
        assert got.json() == unknown.json()
        gateway.get_batch.assert_not_called()
        gateway.cancel_batch.assert_not_called()

    def test_admin_of_another_org_gets_the_unknown_id_404(
        self, auth_client, api_client, org_gateway, store, organization, member
    ):
        org_b = Organization.objects.create(name="Batch Org B")
        admin_b = _make_user(org_b, OrganizationRoles.ADMIN, Level.ADMIN)
        workspace_b = Workspace.objects.create(
            name="Batch Workspace B",
            organization=org_b,
            is_default=True,
            is_active=True,
            created_by=admin_b,
        )
        api_client.set_workspace(workspace_b)
        _submit(auth_client, member)
        assert store[f"agentcc_batch:{BATCH}"] == str(organization.id)
        unknown = _get(api_client, admin_b, batch_id="never-submitted")
        # From B the organization check refuses with 404. A request resolved to A
        # reaches the batch read check (404) while POST cancel is refused at the
        # gateway write permission check (403) because admin_b has no role in A.
        for client, expected_cancel_status in (
            (api_client, status.HTTP_404_NOT_FOUND),
            (auth_client, status.HTTP_403_FORBIDDEN),
        ):
            got = _get(client, admin_b)
            cancelled = _cancel(client, admin_b)
            assert got.status_code == status.HTTP_404_NOT_FOUND
            assert cancelled.status_code == expected_cancel_status
            assert got.json() == unknown.json()
        org_gateway.get_batch.assert_not_called()
        org_gateway.cancel_batch.assert_not_called()

    def test_request_without_an_organization_reaches_no_batch(
        self, auth_client, org_gateway, store, user
    ):
        # A legacy submit cached "" for no organization, which a request with no
        # organization matches. The role lookup must not fall back to the
        # caller's primary organization, where this user is Owner.
        store[f"agentcc_batch:{BATCH}"] = ""
        with patch.object(AgentccGatewayViewSet, "_current_org", return_value=None):
            unknown = _get(auth_client, user, batch_id="never-submitted")
            got = _get(auth_client, user)
            cancelled = _cancel(auth_client, user)
        assert got.status_code == cancelled.status_code == status.HTTP_404_NOT_FOUND
        assert got.json() == unknown.json()
        org_gateway.get_batch.assert_not_called()
        org_gateway.cancel_batch.assert_not_called()

    def test_bound_key_of_an_admin_gets_the_unknown_id_404(
        self, auth_client, gateway, member, admin_key
    ):
        # The key acts as an org Admin, whose role alone would reach the batch.
        key_client = _key_client(admin_key)
        _submit(auth_client, member)
        unknown = _get(key_client, batch_id="never-submitted")
        got = _get(key_client)
        cancelled = _cancel(key_client)
        assert got.status_code == cancelled.status_code == status.HTTP_404_NOT_FOUND
        assert got.json() == cancelled.json() == unknown.json()
        gateway.get_batch.assert_not_called()
        gateway.cancel_batch.assert_not_called()

    def test_bound_key_reaches_the_batch_it_submitted(
        self, gateway, store, admin, admin_key
    ):
        key_client = _key_client(admin_key)
        _submit(key_client)
        assert store[f"agentcc_batch_user:{BATCH}"] == str(admin.id)
        assert _get(key_client).status_code == status.HTTP_200_OK
        assert _cancel(key_client).status_code == status.HTTP_200_OK
        gateway.get_batch.assert_called_once_with(BATCH, org_id=ORG)
        gateway.cancel_batch.assert_called_once_with(BATCH, org_id=ORG)

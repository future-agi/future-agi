"""Regression tests for org-key retirement enforcement, key management boundaries,
and unbound personal key writable-workspace resolution."""

from __future__ import annotations

import uuid

import pytest
from django.test import override_settings
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APIRequestFactory

from accounts.api_key_constants import PERSONAL_KEY_CREATE_URL
from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.permissions import RefusesWorkspaceBoundKey
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import sign_in

pytestmark = pytest.mark.django_db

ORG_KEYS_URL = "/accounts/keys/"
LIST_KEYS_URL = "/accounts/key/get_secret_keys/"
GENERATE_KEY_URL = "/accounts/key/generate_secret_key/"
ENABLE_KEY_URL = "/accounts/key/enable_key/"
DISABLE_KEY_URL = "/accounts/key/disable_key/"
DELETE_KEY_URL = "/accounts/key/delete_secret_key/"


@pytest.fixture(autouse=True)
def _clear_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture(autouse=True)
def _no_product_events(monkeypatch):
    monkeypatch.setattr("accounts.views.keys.get_mixpanel_properties", lambda **_: {})
    monkeypatch.setattr("accounts.views.keys.track_mixpanel_event", lambda *_: None)


def _key_client(key: OrgApiKey) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _session_client(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _make_workspace(
    organization, created_by, *, name: str, is_default: bool = False
) -> Workspace:
    return Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        created_by=created_by,
        is_active=True,
        is_default=is_default,
    )


class TestEnforcedOrgKeyRetirement:
    def test_enforced_mode_returns_410_on_legacy_endpoint_and_401_on_system_key(
        self, monkeypatch
    ):
        monkeypatch.delenv("ENFORCE_ORG_KEY_RETIREMENT", raising=False)
        org = make_organization()
        owner = add_user(org, level=Level.OWNER)
        ws = _make_workspace(org, owner, name="Default WS", is_default=True)
        sys_key = OrgApiKey.no_workspace_objects.create(
            name="Org System Key",
            organization=org,
            workspace=ws,
            type="system",
            enabled=True,
        )
        personal_key = OrgApiKey.no_workspace_objects.create(
            name="Owner Personal Key",
            organization=org,
            workspace=ws,
            user=owner,
            type="user",
            enabled=True,
        )

        owner_session = sign_in(owner, workspace=ws)

        # Grace window (unset): legacy endpoint and system key still work.
        grace_get = owner_session.get(ORG_KEYS_URL)
        assert grace_get.status_code == status.HTTP_200_OK
        grace_sys = _key_client(sys_key).get(LIST_KEYS_URL)
        assert grace_sys.status_code == status.HTTP_200_OK

        # Enforced mode via settings override:
        # 1) Legacy GET/POST /accounts/keys/ return 410 Gone with create_url.
        # 2) Authenticating with the legacy system key returns 401 api_key_retired.
        # 3) Personal user keys remain unaffected.
        with override_settings(ENFORCE_ORG_KEY_RETIREMENT=True):
            enforced_get = owner_session.get(ORG_KEYS_URL)
            assert enforced_get.status_code == status.HTTP_410_GONE
            get_body = enforced_get.json()
            assert get_body["code"] == "api_key_retired"
            assert get_body["create_url"] == PERSONAL_KEY_CREATE_URL

            enforced_post = owner_session.post(ORG_KEYS_URL, {}, format="json")
            assert enforced_post.status_code == status.HTTP_410_GONE
            post_body = enforced_post.json()
            assert post_body["code"] == "api_key_retired"
            assert post_body["create_url"] == PERSONAL_KEY_CREATE_URL

            # Non-browser API-key rotation requests still fail closed at permission check.
            non_browser_post = _key_client(personal_key).post(
                ORG_KEYS_URL, {}, format="json"
            )
            assert non_browser_post.status_code == status.HTTP_403_FORBIDDEN

            sys_key.refresh_from_db()
            assert sys_key.deleted is False
            assert sys_key.enabled is True

            retired_sys_resp = _key_client(sys_key).get(LIST_KEYS_URL)
            assert retired_sys_resp.status_code == status.HTTP_401_UNAUTHORIZED
            retired_body = retired_sys_resp.json()
            assert retired_body["code"] == "api_key_retired"
            assert retired_body["create_url"] == PERSONAL_KEY_CREATE_URL

            personal_resp = _key_client(personal_key).get(LIST_KEYS_URL)
            assert personal_resp.status_code == status.HTTP_200_OK

    def test_enforced_mode_never_auto_creates_system_key_on_get(self, monkeypatch):
        monkeypatch.setenv("ENFORCE_ORG_KEY_RETIREMENT", "true")
        org = make_organization()
        admin = add_user(org, level=Level.ADMIN)
        ws = _make_workspace(org, admin, name="Default WS", is_default=True)

        resp = sign_in(admin, workspace=ws).get(ORG_KEYS_URL)

        assert resp.status_code == status.HTTP_410_GONE
        assert resp.json()["code"] == "api_key_retired"
        assert not OrgApiKey.no_workspace_objects.filter(
            organization=org, type="system"
        ).exists()


class TestSecretKeyViewSetPermissionBoundaries:
    def test_viewer_cannot_list_mint_switch_or_delete_keys(self):
        org = make_organization()
        owner = add_user(org, level=Level.OWNER)
        viewer = add_user(org, level=Level.VIEWER)
        ws = _make_workspace(org, owner, name="Default WS", is_default=True)
        create_workspace_membership(
            workspace=ws, user=viewer, role=OrganizationRoles.WORKSPACE_VIEWER
        )
        owner_key = OrgApiKey.no_workspace_objects.create(
            name="Owner Key",
            organization=org,
            workspace=ws,
            user=owner,
            type="user",
            enabled=True,
        )
        client = _session_client(viewer)

        assert client.get(LIST_KEYS_URL).status_code == status.HTTP_403_FORBIDDEN
        assert (
            client.post(
                GENERATE_KEY_URL, {"key_name": "viewer-key"}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.post(
                DISABLE_KEY_URL, {"key_id": str(owner_key.id)}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.post(
                ENABLE_KEY_URL, {"key_id": str(owner_key.id)}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.delete(
                DELETE_KEY_URL, {"key_id": str(owner_key.id)}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        owner_key.refresh_from_db()
        assert owner_key.enabled is True
        assert owner_key.deleted is False

    def test_member_cannot_switch_or_delete_other_users_or_org_system_key(self):
        org = make_organization()
        owner = add_user(org, level=Level.OWNER)
        member = add_user(org, level=Level.MEMBER)
        ws = _make_workspace(org, owner, name="Default WS", is_default=True)
        create_workspace_membership(
            workspace=ws, user=member, role=OrganizationRoles.WORKSPACE_MEMBER
        )
        owner_key = OrgApiKey.no_workspace_objects.create(
            name="Owner Personal Key",
            organization=org,
            workspace=ws,
            user=owner,
            type="user",
            enabled=True,
        )
        sys_key = OrgApiKey.no_workspace_objects.create(
            name="Org System Key",
            organization=org,
            workspace=ws,
            type="system",
            enabled=True,
        )
        member_key = OrgApiKey.no_workspace_objects.create(
            name="Member Personal Key",
            organization=org,
            workspace=ws,
            user=member,
            type="user",
            enabled=True,
        )
        client = _session_client(member)

        # Cannot disable other user's key or org system key.
        assert (
            client.post(
                DISABLE_KEY_URL, {"key_id": str(owner_key.id)}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            client.post(
                DISABLE_KEY_URL, {"key_id": str(sys_key.id)}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        # Cannot delete other user's key or org system key.
        assert (
            client.delete(
                DELETE_KEY_URL, {"key_id": str(owner_key.id)}, format="json"
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert (
            client.delete(
                DELETE_KEY_URL, {"key_id": str(sys_key.id)}, format="json"
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        # Can still toggle their own personal key.
        assert (
            client.post(
                DISABLE_KEY_URL, {"key_id": str(member_key.id)}, format="json"
            ).status_code
            == status.HTTP_200_OK
        )
        assert (
            client.post(
                ENABLE_KEY_URL, {"key_id": str(member_key.id)}, format="json"
            ).status_code
            == status.HTTP_200_OK
        )
        owner_key.refresh_from_db()
        sys_key.refresh_from_db()
        assert owner_key.enabled is True and owner_key.deleted is False
        assert sys_key.enabled is True and sys_key.deleted is False

    def test_workspace_bound_owner_key_cannot_manage_other_users_org_or_other_workspace_keys(
        self,
    ):
        org = make_organization()
        owner = add_user(org, level=Level.OWNER)
        teammate = add_user(org, level=Level.MEMBER)
        ws_default = _make_workspace(org, owner, name="Default WS", is_default=True)
        ws_other = _make_workspace(org, owner, name="Other WS", is_default=False)

        bound_owner_key = OrgApiKey.no_workspace_objects.create(
            name="Owner Bound Key",
            organization=org,
            workspace=ws_default,
            user=owner,
            type="user",
            enabled=True,
        )
        owner_own_same_ws_key = OrgApiKey.no_workspace_objects.create(
            name="Owner Other Own Key",
            organization=org,
            workspace=ws_default,
            user=owner,
            type="user",
            enabled=True,
        )
        teammate_same_ws_key = OrgApiKey.no_workspace_objects.create(
            name="Teammate Key",
            organization=org,
            workspace=ws_default,
            user=teammate,
            type="user",
            enabled=True,
        )
        org_system_key = OrgApiKey.no_workspace_objects.create(
            name="Org System Key",
            organization=org,
            workspace=ws_default,
            type="system",
            enabled=True,
        )
        unbound_owner_key = OrgApiKey(
            name="Owner Unbound Key",
            organization=org,
            workspace=None,
            user=owner,
            type="user",
            enabled=True,
        )
        unbound_owner_key.disable_auto_workspace_assignment = True
        unbound_owner_key.save(force_insert=True)

        other_ws_coding_agent_key = OrgApiKey.no_workspace_objects.create(
            name="Other WS Coding Agent",
            organization=org,
            workspace=ws_other,
            minted_by=owner,
            simulation_environment_id=uuid.uuid4(),
            type="coding_agent",
            enabled=True,
        )

        client = _key_client(bound_owner_key)

        # Listing with a workspace-bound key never exposes system, unbound, or other-workspace keys.
        list_resp = client.get(LIST_KEYS_URL)
        assert list_resp.status_code == status.HTTP_200_OK
        rows = list_resp.json()["result"]["table"]
        listed_ids = {str(row["id"]) for row in rows}
        assert str(org_system_key.id) not in listed_ids
        assert str(unbound_owner_key.id) not in listed_ids
        assert str(other_ws_coding_agent_key.id) not in listed_ids
        teammate_row = next(
            row for row in rows if str(row["id"]) == str(teammate_same_ws_key.id)
        )
        assert teammate_row["can_switch"] is False

        # Refused (403) on disable, enable, and delete for org system, unbound,
        # other-workspace coding_agent, and teammate keys.
        for target in (
            org_system_key,
            unbound_owner_key,
            other_ws_coding_agent_key,
            teammate_same_ws_key,
        ):
            for method, url in (
                ("post", DISABLE_KEY_URL),
                ("post", ENABLE_KEY_URL),
                ("delete", DELETE_KEY_URL),
            ):
                resp = getattr(client, method)(
                    url, {"key_id": str(target.id)}, format="json"
                )
                assert resp.status_code == status.HTTP_403_FORBIDDEN, (
                    f"Expected 403 for {method} {url} on {target.name}, got {resp.status_code}: {resp.data}"
                )
                if target in (
                    org_system_key,
                    unbound_owner_key,
                    other_ws_coding_agent_key,
                ):
                    assert resp.json()["detail"] == RefusesWorkspaceBoundKey.message
            target.refresh_from_db()
            assert target.enabled is True
            assert target.deleted is False

        # Managing the caller's own key inside the same bound workspace still works.
        assert (
            client.post(
                DISABLE_KEY_URL,
                {"key_id": str(owner_own_same_ws_key.id)},
                format="json",
            ).status_code
            == status.HTTP_200_OK
        )
        assert (
            client.post(
                ENABLE_KEY_URL,
                {"key_id": str(owner_own_same_ws_key.id)},
                format="json",
            ).status_code
            == status.HTTP_200_OK
        )

        # Cross-org key still returns 400 KEY_DOES_NOT_EXIST (no existence leak).
        other_org = make_organization()
        other_org_owner = add_user(other_org, level=Level.OWNER)
        other_org_key = make_key(
            other_org, other_org_owner, key_type="user", user=other_org_owner
        )
        cross_resp = client.post(
            DISABLE_KEY_URL, {"key_id": str(other_org_key.id)}, format="json"
        )
        assert cross_resp.status_code == status.HTTP_400_BAD_REQUEST


class TestUnboundPersonalKeyWritableWorkspaceDefault:
    def test_unbound_personal_key_skips_viewer_only_workspace_for_writable_one(self):
        org = make_organization()
        owner = add_user(org, level=Level.OWNER)
        member = add_user(org, level=Level.MEMBER)
        membership = OrganizationMembership.no_workspace_objects.get(
            user=member, organization=org
        )

        ws_viewer = _make_workspace(org, owner, name="Viewer Default", is_default=True)
        ws_writable = _make_workspace(
            org, owner, name="Writable Workspace", is_default=False
        )
        create_workspace_membership(
            workspace=ws_viewer,
            user=member,
            organization_membership=membership,
            role=OrganizationRoles.WORKSPACE_VIEWER,
        )
        create_workspace_membership(
            workspace=ws_writable,
            user=member,
            organization_membership=membership,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )

        # Even if the user's saved UI preference points at the viewer-only workspace,
        # an unbound personal key without an explicit workspace_id must pick the
        # writable workspace so writes succeed.
        member.config = {
            "orgWorkspaceMap": {str(org.id): str(ws_viewer.id)},
            "currentWorkspaceId": str(ws_viewer.id),
        }
        member.save(update_fields=["config"])

        unbound_key = OrgApiKey(
            name="Unbound Personal Key",
            organization=org,
            workspace=None,
            user=member,
            type="user",
            enabled=True,
        )
        unbound_key.disable_auto_workspace_assignment = True
        unbound_key.save(force_insert=True)

        auth = APIKeyAuthentication()
        factory = APIRequestFactory()

        # Unbound key without explicit header resolves to the writable workspace.
        write_req = factory.post(
            "/tracer/traces/",
            HTTP_X_API_KEY=unbound_key.api_key,
            HTTP_X_SECRET_KEY=unbound_key.secret_key,
        )
        authed_user, _ = auth.authenticate(write_req)
        assert authed_user.pk == member.pk
        assert write_req.workspace.pk == ws_writable.pk

        # Explicit X-Workspace-Id header still honors the named workspace as before:
        # reads succeed on the viewer workspace and writes are refused.
        explicit_read_req = factory.get(
            "/tracer/traces/",
            HTTP_X_API_KEY=unbound_key.api_key,
            HTTP_X_SECRET_KEY=unbound_key.secret_key,
            HTTP_X_WORKSPACE_ID=str(ws_viewer.id),
        )
        auth.authenticate(explicit_read_req)
        assert explicit_read_req.workspace.pk == ws_viewer.pk

        explicit_write_req = factory.post(
            "/tracer/traces/",
            HTTP_X_API_KEY=unbound_key.api_key,
            HTTP_X_SECRET_KEY=unbound_key.secret_key,
            HTTP_X_WORKSPACE_ID=str(ws_viewer.id),
        )
        with pytest.raises(PermissionDenied):
            auth.authenticate(explicit_write_req)

    def test_unbound_personal_key_falls_back_to_viewer_workspace_when_none_writable(
        self,
    ):
        org = make_organization()
        owner = add_user(org, level=Level.OWNER)
        member = add_user(org, level=Level.MEMBER)
        membership = OrganizationMembership.no_workspace_objects.get(
            user=member, organization=org
        )

        ws_viewer = _make_workspace(org, owner, name="Only Viewer WS", is_default=True)
        create_workspace_membership(
            workspace=ws_viewer,
            user=member,
            organization_membership=membership,
            role=OrganizationRoles.WORKSPACE_VIEWER,
        )

        unbound_key = OrgApiKey(
            name="Unbound Viewer-Only Member Key",
            organization=org,
            workspace=None,
            user=member,
            type="user",
            enabled=True,
        )
        unbound_key.disable_auto_workspace_assignment = True
        unbound_key.save(force_insert=True)

        auth = APIKeyAuthentication()
        factory = APIRequestFactory()

        read_req = factory.get(
            "/tracer/traces/",
            HTTP_X_API_KEY=unbound_key.api_key,
            HTTP_X_SECRET_KEY=unbound_key.secret_key,
        )
        auth.authenticate(read_req)
        assert read_req.workspace.pk == ws_viewer.pk

        write_req = factory.post(
            "/tracer/traces/",
            HTTP_X_API_KEY=unbound_key.api_key,
            HTTP_X_SECRET_KEY=unbound_key.secret_key,
        )
        with pytest.raises(PermissionDenied):
            auth.authenticate(write_req)

    def test_explicitly_bound_viewer_key_keeps_its_bound_workspace(self):
        org = make_organization()
        owner = add_user(org, level=Level.OWNER)
        member = add_user(org, level=Level.MEMBER)
        membership = OrganizationMembership.no_workspace_objects.get(
            user=member, organization=org
        )

        ws_viewer = _make_workspace(org, owner, name="Viewer WS", is_default=True)
        ws_writable = _make_workspace(org, owner, name="Writable WS", is_default=False)
        create_workspace_membership(
            workspace=ws_viewer,
            user=member,
            organization_membership=membership,
            role=OrganizationRoles.WORKSPACE_VIEWER,
        )
        create_workspace_membership(
            workspace=ws_writable,
            user=member,
            organization_membership=membership,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )

        bound_key = OrgApiKey.no_workspace_objects.create(
            name="Bound Viewer Key",
            organization=org,
            workspace=ws_viewer,
            user=member,
            type="user",
            enabled=True,
        )
        auth = APIKeyAuthentication()
        factory = APIRequestFactory()
        read_req = factory.get(
            "/tracer/traces/",
            HTTP_X_API_KEY=bound_key.api_key,
            HTTP_X_SECRET_KEY=bound_key.secret_key,
        )
        auth.authenticate(read_req)
        assert read_req.workspace.pk == ws_viewer.pk

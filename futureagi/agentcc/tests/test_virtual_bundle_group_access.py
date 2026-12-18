from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import connection

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.contracts.gateway_admin import MCPVirtualServerConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import _build_payload
from agentcc.services.connector_virtual_bundles import (
    GROUP_PRINCIPAL_PREFIX,
    can_teammate_access_bundle,
    extract_allowed_groups,
    normalize_allowed_groups,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

VIRTUAL_BUNDLES_URL = "/agentcc/connectors/virtual-bundles/"


def test_group_principals_validate_against_gateway_contract_and_round_trip():
    groups = normalize_allowed_groups(["ws-eng", "group:ws-ops", "ws-eng", "  "])
    assert groups == ["ws-eng", "ws-ops"]

    payload = {
        "id": "vs_eng123",
        "title": "Engineering bundle",
        "members": ["github"],
        "naming": "prefixed",
        "access": {
            "keys": ["key_ci"],
            "agents": ["agent_build"],
            "users": [
                "user_direct",
                f"{GROUP_PRINCIPAL_PREFIX}ws-eng",
                f"{GROUP_PRINCIPAL_PREFIX}ws-ops",
            ],
        },
    }
    validated = MCPVirtualServerConfig.model_validate(payload)
    dumped = validated.model_dump(exclude_none=True)

    assert extract_allowed_groups(dumped) == ["ws-eng", "ws-ops"]
    assert "user_direct" in dumped["access"]["users"]


def test_group_access_allows_member_and_denies_non_member_while_keeping_compat():
    bundle = {
        "id": "vs_eng123",
        "members": ["github"],
        "access": {
            "keys": ["key_ci"],
            "agents": ["agent_build"],
            "users": ["user_direct", "group:ws-eng"],
        },
    }

    # Teammate in an allowed group can access/invoke the bundle.
    assert can_teammate_access_bundle(
        bundle,
        user_id="user_alice",
        user_group_ids=["ws-eng"],
    )
    # Teammate outside allowed groups (and without allowed key/agent/user) is denied.
    assert not can_teammate_access_bundle(
        bundle,
        user_id="user_bob",
        user_group_ids=["ws-marketing"],
    )
    # Existing key, agent, and direct user access remain compatible.
    assert can_teammate_access_bundle(bundle, key_id="key_ci")
    assert can_teammate_access_bundle(bundle, agent_id="agent_build")
    assert can_teammate_access_bundle(bundle, user_id="user_direct")

    # Organization-default and unrestricted bundles allow every org caller.
    assert can_teammate_access_bundle(
        {"members": ["github"], "access": {"default_for_org": True}},
        user_id="user_anyone",
        user_group_ids=[],
    )
    assert can_teammate_access_bundle(
        {"members": ["github"]},
        user_id="user_anyone",
        user_group_ids=[],
    )


def _create_member_client(organization, email: str, workspace):
    user = User.objects.create_user(
        email=email,
        password="testpassword123",
        name=email.split("@")[0],
        organization=organization,
        organization_role=OrganizationRoles.MEMBER.value,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER.value,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    ws_membership = WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=user,
        organization_membership=org_membership,
        role=OrganizationRoles.WORKSPACE_MEMBER.value,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return user, ws_membership, client


def _last_pushed_mcp(mock_request) -> dict:
    for call in reversed(mock_request.call_args_list):
        args, kwargs = call
        if (
            args
            and args[0] == "PUT"
            and "/orgs/" in str(args[1])
            and str(args[1]).endswith("/config")
        ):
            body = (
                kwargs.get("json_body")
                or kwargs.get("json")
                or (args[2] if len(args) > 2 else {})
            )
            return body.get("mcp") or {}
    raise AssertionError(
        f"No PUT /-/orgs/.../config call captured: {mock_request.call_args_list}"
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestVirtualBundleGroupAccessEndToEnd:
    def _seed_connected_org(self, org):
        return AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            mcp={
                "enabled": True,
                "servers": {
                    "github": {"url": "https://api.github.com/mcp"},
                    "linear": {"url": "https://mcp.linear.app/mcp"},
                },
            },
        )

    @patch("agentcc.services.gateway_client.GatewayClient._request")
    def test_group_restricted_bundle_config_push_teammate_access_and_membership_sync(
        self, gateway_request, auth_client, user, django_capture_on_commit_callbacks
    ):
        gateway_request.return_value = {}
        org = user.organization
        self._seed_connected_org(org)

        ws_eng = Workspace.objects.create(name="Engineering Group", organization=org)
        ws_mkt = Workspace.objects.create(name="Marketing Group", organization=org)

        alice, alice_ws_membership, alice_client = _create_member_client(
            org, f"alice-{org.id}@example.com", ws_eng
        )
        bob, _, bob_client = _create_member_client(
            org, f"bob-{org.id}@example.com", ws_mkt
        )
        charlie, _, charlie_client = _create_member_client(
            org, f"charlie-{org.id}@example.com", ws_mkt
        )
        inactive_eng_user, inactive_ws_membership, _ = _create_member_client(
            org, f"inactive-{org.id}@example.com", ws_eng
        )
        inactive_ws_membership.is_active = False
        inactive_ws_membership.save(update_fields=["is_active"])

        # Cross-org workspace must never leak members into this org's pushed config.
        other_org = Organization.objects.create(name="Foreign Org")
        other_ws = Workspace.objects.create(name="Foreign Eng", organization=other_org)
        other_user, _, _ = _create_member_client(
            other_org, f"foreign-{other_org.id}@example.com", other_ws
        )

        # Save a group-restricted bundle (ws_eng + foreign other_ws) and an open bundle.
        resp_eng = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {
                "slug": "eng-bundle",
                "title": "Engineering Bundle",
                "connectors": ["github"],
                "mode": "direct",
                "allowed_groups": [str(ws_eng.id), str(other_ws.id)],
            },
            format="json",
        )
        assert resp_eng.status_code == 200, resp_eng.json()
        assert resp_eng.json()["result"]["allowed_groups"] == [
            str(ws_eng.id),
            str(other_ws.id),
        ]

        # Stored config preserves canonical group:<id> principals without raw member IDs.
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=org, is_active=True, deleted=False
        )
        assert active.mcp["virtual_servers"]["eng-bundle"]["access"]["users"] == [
            f"{GROUP_PRINCIPAL_PREFIX}{ws_eng.id}",
            f"{GROUP_PRINCIPAL_PREFIX}{other_ws.id}",
        ]

        # Gateway push payload resolves active ws_eng members while preserving group markers
        # and excluding non-members, inactive memberships, and foreign-org workspaces.
        pushed_mcp = _last_pushed_mcp(gateway_request)
        pushed_users = pushed_mcp["virtual_servers"]["eng-bundle"]["access"]["users"]
        assert f"{GROUP_PRINCIPAL_PREFIX}{ws_eng.id}" in pushed_users
        assert str(alice.id) in pushed_users
        assert str(bob.id) not in pushed_users
        assert str(charlie.id) not in pushed_users
        assert str(inactive_eng_user.id) not in pushed_users
        assert str(other_user.id) not in pushed_users

        # Save an unrestricted org bundle for contrast.
        resp_open = auth_client.post(
            VIRTUAL_BUNDLES_URL,
            {
                "slug": "open-bundle",
                "title": "Open Bundle",
                "connectors": ["linear"],
                "mode": "direct",
            },
            format="json",
        )
        assert resp_open.status_code == 200, resp_open.json()

        # Server-side GET enforces can_teammate_access_bundle: Alice sees eng-bundle,
        # Bob (non-member) is denied visibility of eng-bundle, admin sees all.
        alice_slugs = [
            b["slug"]
            for b in alice_client.get(VIRTUAL_BUNDLES_URL).json()["result"]["bundles"]
        ]
        bob_slugs = [
            b["slug"]
            for b in bob_client.get(VIRTUAL_BUNDLES_URL).json()["result"]["bundles"]
        ]
        admin_slugs = [
            b["slug"]
            for b in auth_client.get(VIRTUAL_BUNDLES_URL).json()["result"]["bundles"]
        ]
        assert alice_slugs == ["eng-bundle", "open-bundle"]
        assert bob_slugs == ["open-bundle"]
        assert admin_slugs == ["eng-bundle", "open-bundle"]

        # Adding Charlie to ws_eng triggers signal resync -> gateway payload now allows Charlie.
        gateway_request.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            charlie_eng_membership = WorkspaceMembership.no_workspace_objects.create(
                workspace=ws_eng,
                user=charlie,
                role=OrganizationRoles.WORKSPACE_MEMBER.value,
                level=Level.WORKSPACE_MEMBER,
                is_active=True,
            )
        pushed_after_add = _last_pushed_mcp(gateway_request)
        users_after_add = pushed_after_add["virtual_servers"]["eng-bundle"]["access"][
            "users"
        ]
        assert str(alice.id) in users_after_add
        assert str(charlie.id) in users_after_add
        charlie_slugs = [
            b["slug"]
            for b in charlie_client.get(VIRTUAL_BUNDLES_URL).json()["result"]["bundles"]
        ]
        assert charlie_slugs == ["eng-bundle", "open-bundle"]

        # Removing Alice from ws_eng triggers signal resync -> Alice is immediately revoked.
        gateway_request.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            alice_ws_membership.is_active = False
            alice_ws_membership.save(update_fields=["is_active"])
        pushed_after_remove = _last_pushed_mcp(gateway_request)
        users_after_remove = pushed_after_remove["virtual_servers"]["eng-bundle"][
            "access"
        ]["users"]
        assert str(alice.id) not in users_after_remove
        assert str(charlie.id) in users_after_remove
        alice_slugs_after = [
            b["slug"]
            for b in alice_client.get(VIRTUAL_BUNDLES_URL).json()["result"]["bundles"]
        ]
        assert alice_slugs_after == ["open-bundle"]

        # Deleting the final member keeps canonical group:<id> markers non-empty so the
        # gateway never treats an empty group as open to the whole organization.
        gateway_request.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            charlie_eng_membership.delete()
        pushed_after_empty = _last_pushed_mcp(gateway_request)
        users_after_empty = pushed_after_empty["virtual_servers"]["eng-bundle"][
            "access"
        ]["users"]
        assert users_after_empty == [
            f"{GROUP_PRINCIPAL_PREFIX}{ws_eng.id}",
            f"{GROUP_PRINCIPAL_PREFIX}{other_ws.id}",
        ]
        assert connection.vendor == "postgresql"

    def test_build_payload_expands_virtual_server_groups_without_mutating_stored_config(
        self, user
    ):
        org = user.organization
        ws_eng = Workspace.objects.create(name="Build Payload Eng", organization=org)
        alice, _, _ = _create_member_client(
            org, f"payload-alice-{org.id}@example.com", ws_eng
        )

        stored_mcp = {
            "enabled": True,
            "servers": {"github": {"url": "https://api.github.com/mcp"}},
            "virtual_servers": {
                "eng": {
                    "id": "vs_01M4ZEB9E0J3AADR85Z4T4428X",
                    "members": ["github"],
                    "access": {
                        "users": [
                            "direct-user-1",
                            f"{GROUP_PRINCIPAL_PREFIX}{ws_eng.id}",
                        ],
                        "rules": [
                            {
                                "match": {
                                    "user_ids": [f"{GROUP_PRINCIPAL_PREFIX}{ws_eng.id}"]
                                },
                                "deny": ["github/delete_repo"],
                            }
                        ],
                    },
                }
            },
        }
        cfg = AgentccOrgConfig.no_workspace_objects.create(
            organization=org, version=1, is_active=True, mcp=stored_mcp
        )
        payload = _build_payload(str(org.id), cfg)
        pushed_vs = payload["mcp"]["virtual_servers"]["eng"]
        assert pushed_vs["access"]["users"] == [
            "direct-user-1",
            f"{GROUP_PRINCIPAL_PREFIX}{ws_eng.id}",
            str(alice.id),
        ]
        assert pushed_vs["access"]["rules"][0]["match"]["user_ids"] == [
            f"{GROUP_PRINCIPAL_PREFIX}{ws_eng.id}",
            str(alice.id),
        ]
        # Original config.mcp remains untouched.
        assert cfg.mcp["virtual_servers"]["eng"]["access"]["users"] == [
            "direct-user-1",
            f"{GROUP_PRINCIPAL_PREFIX}{ws_eng.id}",
        ]

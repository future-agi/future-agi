"""Falcon memory and skill reads for members with and without a workspace.

Both members use organization-bound sign-in sessions. Every request goes
through the real token authentication with no workspace selected, so the
server resolves the workspace itself.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import FalconMemory, MCPConnector, Skill
from saml2_auth.models import SAMLMetadataModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

MEMORY_URL = "/falcon-ai/memory/"
SKILLS_URL = "/falcon-ai/skills/"
CONNECTORS_URL = "/falcon-ai/mcp-connectors/"


def _member(organization):
    member = User.objects.create_user(
        email=f"falcon-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="test-password-not-a-secret",
        name="Falcon Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    return member, membership


def _bound_client(member, organization, idp):
    token_row = AuthToken.objects.create(
        user=member,
        auth_type=AuthTokenType.ACCESS.value,
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=organization,
        origin_idp=idp,
        origin_idp_generation=idp.security_generation,
        last_used_at=timezone.now(),
    )
    token = generate_encrypted_message(
        {"user_id": str(member.id), "id": str(token_row.id)}
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


@pytest.fixture
def falcon_members(user, workspace):
    """Workspace A (the org default) with a member, plus a member with none."""
    # The user fixture leaves workspace A in context, and saving a row with
    # no workspace or organization would otherwise fill them in from it.
    clear_workspace_context()
    organization = user.organization
    marker = uuid.uuid4().hex
    idp = SAMLMetadataModel.no_workspace_objects.create(
        id=str(uuid.uuid4()),
        organization=organization,
        is_enabled=True,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"falcon-reads-{marker}",
    )

    a_member, a_membership = _member(organization)
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=a_member,
        organization_membership=a_membership,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    unassigned_member, unassigned_membership = _member(organization)

    memory = FalconMemory.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        key=f"memory-key-{marker}",
        value=f"memory-value-{marker}",
        created_by=user,
    )
    skill = Skill.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Workspace Skill {marker}",
        slug=f"workspace-skill-{marker}",
        description="",
        instructions=f"skill-instructions-{marker}",
        trigger_phrases=["workspace skill"],
        is_builtin=False,
        created_by=user,
    )
    builtin = Skill.no_workspace_objects.create(
        organization=None,
        workspace=None,
        name=f"Builtin Skill {marker}",
        slug=f"builtin-skill-{marker}",
        description="",
        instructions=f"builtin-instructions-{marker}",
        is_builtin=True,
    )
    connector = MCPConnector.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Workspace Connector {marker}",
        server_url=f"https://example.com/mcp-{marker}",
        created_by=user,
    )
    return SimpleNamespace(
        owner=user,
        organization=organization,
        workspace=workspace,
        a_member=a_member,
        unassigned_member=unassigned_member,
        unassigned_membership=unassigned_membership,
        a_client=_bound_client(a_member, organization, idp),
        unassigned_client=_bound_client(unassigned_member, organization, idp),
        memory=memory,
        skill=skill,
        builtin=builtin,
        connector=connector,
    )


def _get(client, url):
    # Test settings omit the middleware that clears per-request context.
    clear_workspace_context()
    return client.get(url)


def _memory_values(response):
    assert response.status_code == 200, response.content
    return [row["value"] for row in response.data["results"]]


def _skill_ids(response):
    assert response.status_code == 200, response.content
    return {str(row["id"]) for row in response.data["results"]}


def _chat_socket_workspace(member, organization):
    """Workspace the chat socket picks when the client names none."""
    consumer = FalconAIConsumer()
    consumer.user = member
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    clear_workspace_context()
    return async_to_sync(consumer._get_workspace)()


@pytest.mark.django_db
class TestFalconReadsWithoutWorkspace:
    def test_memory_list_shows_values_only_to_the_workspace_member(
        self, falcon_members
    ):
        value = falcon_members.memory.value

        a_values = _memory_values(_get(falcon_members.a_client, MEMORY_URL))
        unassigned_values = _memory_values(
            _get(falcon_members.unassigned_client, MEMORY_URL)
        )

        assert value in a_values
        assert value not in unassigned_values
        assert unassigned_values == []

    def test_skill_list_shows_workspace_skills_only_to_the_workspace_member(
        self, falcon_members
    ):
        skill_id = str(falcon_members.skill.id)
        builtin_id = str(falcon_members.builtin.id)

        a_ids = _skill_ids(_get(falcon_members.a_client, SKILLS_URL))
        unassigned_ids = _skill_ids(_get(falcon_members.unassigned_client, SKILLS_URL))

        assert skill_id in a_ids
        assert skill_id not in unassigned_ids
        # Global builtins stay visible to every organization member.
        assert builtin_id in a_ids
        assert builtin_id in unassigned_ids

    def test_skill_detail_returns_instructions_only_to_the_workspace_member(
        self, falcon_members
    ):
        skill = falcon_members.skill
        url = f"{SKILLS_URL}{skill.id}/"

        a_resp = _get(falcon_members.a_client, url)
        unassigned_resp = _get(falcon_members.unassigned_client, url)

        assert a_resp.status_code == 200, a_resp.content
        assert a_resp.data["result"]["instructions"] == skill.instructions
        assert unassigned_resp.status_code in (403, 404)
        assert skill.instructions not in unassigned_resp.content.decode()

    def test_builtin_skill_detail_stays_visible_without_a_workspace(
        self, falcon_members
    ):
        builtin = falcon_members.builtin

        resp = _get(falcon_members.unassigned_client, f"{SKILLS_URL}{builtin.id}/")

        assert resp.status_code == 200, resp.content
        assert resp.data["result"]["instructions"] == builtin.instructions

    def test_connector_list_shows_connectors_only_to_the_workspace_member(
        self, falcon_members
    ):
        connector = falcon_members.connector

        a_resp = _get(falcon_members.a_client, CONNECTORS_URL)
        unassigned_resp = _get(falcon_members.unassigned_client, CONNECTORS_URL)

        assert a_resp.status_code == 200, a_resp.content
        assert unassigned_resp.status_code == 200, unassigned_resp.content
        a_ids = {str(row["id"]) for row in a_resp.data["results"]}
        assert str(connector.id) in a_ids
        assert unassigned_resp.data["results"] == []
        assert connector.server_url not in unassigned_resp.content.decode()

    def test_connector_detail_returns_only_to_the_workspace_member(
        self, falcon_members
    ):
        connector = falcon_members.connector
        url = f"{CONNECTORS_URL}{connector.id}/"

        a_resp = _get(falcon_members.a_client, url)
        unassigned_resp = _get(falcon_members.unassigned_client, url)

        assert a_resp.status_code == 200, a_resp.content
        assert a_resp.data["result"]["server_url"] == connector.server_url
        assert unassigned_resp.status_code in (403, 404)
        assert connector.server_url not in unassigned_resp.content.decode()


# The socket helpers run their queries through database_sync_to_async, which
# needs real transactions rather than the per-test rollback block.
@pytest.mark.django_db(transaction=True)
class TestFalconChatSocketWithoutWorkspace:
    def test_chat_socket_picks_a_workspace_only_for_its_members(self, falcon_members):
        a_workspace = _chat_socket_workspace(
            falcon_members.a_member, falcon_members.organization
        )
        unassigned_workspace = _chat_socket_workspace(
            falcon_members.unassigned_member, falcon_members.organization
        )

        assert a_workspace == falcon_members.workspace
        assert unassigned_workspace is None

    def test_chat_socket_picks_the_member_workspace_over_the_default(
        self, falcon_members
    ):
        other = Workspace.no_workspace_objects.create(
            organization=falcon_members.organization,
            name=f"Other {uuid.uuid4().hex[:8]}",
            is_default=False,
            is_active=True,
            created_by=falcon_members.owner,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=other,
            user=falcon_members.unassigned_member,
            organization_membership=falcon_members.unassigned_membership,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )

        picked = _chat_socket_workspace(
            falcon_members.unassigned_member, falcon_members.organization
        )

        assert picked == other

    def test_chat_agent_does_not_run_without_a_workspace(
        self, falcon_members, monkeypatch
    ):
        tool_context = Mock()
        agent_loop = Mock()
        send_json = AsyncMock()
        monkeypatch.setattr("ee.falcon_ai.consumers.ToolContext", tool_context)
        monkeypatch.setattr("ee.falcon_ai.consumers.AgentLoop", agent_loop)
        monkeypatch.setattr("ee.falcon_ai.consumers.StreamBuffer", Mock())
        consumer = FalconAIConsumer()
        consumer.user = falcon_members.unassigned_member
        consumer.organization = falcon_members.organization
        consumer.organization_id = str(falcon_members.organization.id)
        consumer.workspace = None
        monkeypatch.setattr(consumer, "send_json", send_json)

        async_to_sync(consumer._run_agent)("conversation-1", "Hello", "")

        tool_context.assert_not_called()
        agent_loop.assert_not_called()
        send_json.assert_awaited_once_with(
            {
                "type": "error",
                "data": {
                    "error": "No workspace is available for this chat",
                    "conversation_id": "conversation-1",
                },
            }
        )

"""Organization and workspace scoping for knowledge_base links on version restore."""

import uuid

import pytest
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import KnowledgeBaseFile
from simulate.models import AgentDefinition, AgentVersion
from tfc.middleware.workspace_context import clear_workspace_context, workspace_context

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

KB_NOT_FOUND = "Knowledge base not found in your organization."


@pytest.fixture(autouse=True)
def _reset_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _restore_url(agent_id, version_id):
    return f"/simulate/agent-definitions/{agent_id}/versions/{version_id}/restore/"


def _create_kb(organization, *, name, workspace=None, deleted=False):
    clear_workspace_context()
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        deleted=deleted,
    )
    expected_ws = workspace.pk if workspace is not None else None
    assert kb.workspace_id == expected_ws
    return kb


def _create_agent_and_version(
    organization,
    workspace,
    *,
    name="Original Agent",
    knowledge_base=None,
):
    clear_workspace_context()
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="Restore knowledge base scope test agent",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
        knowledge_base=knowledge_base,
    )
    version = agent.create_version(
        description="Initial version",
        commit_message="Initial version",
        status=AgentVersion.StatusChoices.ACTIVE,
        organization_id=organization.id,
        workspace=workspace,
    )
    return agent, version


def _set_snapshot_kb(version, kb_value, *, agent_name="Restored Name"):
    snapshot = dict(version.configuration_snapshot or {})
    snapshot["agent_name"] = agent_name
    snapshot["knowledge_base"] = kb_value
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(
        configuration_snapshot=snapshot
    )
    version.refresh_from_db()


def test_restore_links_accessible_same_workspace_and_legacy_knowledge_bases(
    auth_client, organization, workspace
):
    own_kb = _create_kb(organization, name="Own Workspace KB", workspace=workspace)
    legacy_kb = _create_kb(organization, name="Legacy Org KB", workspace=None)
    agent, version = _create_agent_and_version(organization, workspace)
    assert workspace.is_default

    _set_snapshot_kb(version, str(own_kb.id), agent_name="With Own KB")
    own_resp = auth_client.post(_restore_url(agent.id, version.id), {}, format="json")
    assert own_resp.status_code == status.HTTP_200_OK, own_resp.json()
    agent.refresh_from_db()
    assert agent.knowledge_base_id == own_kb.id
    assert agent.agent_name == "With Own KB"

    _set_snapshot_kb(version, str(legacy_kb.id), agent_name="With Legacy KB")
    legacy_resp = auth_client.post(
        _restore_url(agent.id, version.id), {}, format="json"
    )
    assert legacy_resp.status_code == status.HTTP_200_OK, legacy_resp.json()
    agent.refresh_from_db()
    assert agent.knowledge_base_id == legacy_kb.id
    assert agent.agent_name == "With Legacy KB"

    _set_snapshot_kb(version, None, agent_name="Cleared KB")
    clear_resp = auth_client.post(_restore_url(agent.id, version.id), {}, format="json")
    assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.json()
    agent.refresh_from_db()
    assert agent.knowledge_base_id is None
    assert agent.agent_name == "Cleared KB"


def test_restore_refuses_inaccessible_knowledge_base_with_uniform_error(
    auth_client, user, organization, workspace
):
    current_kb = _create_kb(organization, name="Current KB", workspace=workspace)
    other_workspace = Workspace.objects.create(
        name="Other Non-Default Workspace",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    other_ws_kb = _create_kb(
        organization, name="Other Workspace KB", workspace=other_workspace
    )
    deleted_kb = _create_kb(
        organization, name="Soft Deleted KB", workspace=workspace, deleted=True
    )
    foreign_org = Organization.objects.create(name="Foreign Restore Org")
    foreign_ws = Workspace.objects.create(
        name="Foreign Default Workspace",
        organization=foreign_org,
        is_active=True,
        is_default=True,
        created_by=user,
    )
    foreign_kb = _create_kb(foreign_org, name="Foreign Org KB", workspace=foreign_ws)

    agent, version = _create_agent_and_version(
        organization,
        workspace,
        name="Current Name",
        knowledge_base=current_kb,
    )

    inaccessible_values = [
        str(foreign_kb.id),
        str(other_ws_kb.id),
        str(deleted_kb.id),
        str(uuid.uuid4()),
        "not-a-valid-uuid",
    ]
    bodies = []
    for raw_kb in inaccessible_values:
        _set_snapshot_kb(version, raw_kb, agent_name="Should Not Apply")
        response = auth_client.post(
            _restore_url(agent.id, version.id), {}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        body = response.json()
        assert body["message"] == KB_NOT_FOUND
        bodies.append(body)

        agent.refresh_from_db()
        assert agent.knowledge_base_id == current_kb.id
        assert agent.agent_name == "Current Name"

    assert all(body == bodies[0] for body in bodies[1:])


def test_non_default_workspace_restore_accepts_only_its_own_workspace_kb(
    auth_client, user, organization, workspace
):
    ws_a = Workspace.objects.create(
        name="Non-Default Workspace A",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    ws_b = Workspace.objects.create(
        name="Non-Default Workspace B",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    ws_a_kb = _create_kb(organization, name="WS A KB", workspace=ws_a)
    ws_b_kb = _create_kb(organization, name="WS B KB", workspace=ws_b)
    default_kb = _create_kb(organization, name="Default WS KB", workspace=workspace)
    legacy_kb = _create_kb(organization, name="Legacy Null KB", workspace=None)
    foreign_org = Organization.objects.create(name="Foreign Workspace Restore Org")
    foreign_kb = _create_kb(foreign_org, name="Foreign KB", workspace=None)

    agent, version = _create_agent_and_version(
        organization, ws_a, name="WS A Original", knowledge_base=ws_a_kb
    )
    agent.knowledge_base = None
    agent.save(update_fields=["knowledge_base"])

    auth_client.set_workspace(ws_a)
    try:
        for blocked_kb in (ws_b_kb, default_kb, legacy_kb, foreign_kb):
            _set_snapshot_kb(version, str(blocked_kb.id), agent_name="Blocked")
            resp = auth_client.post(
                _restore_url(agent.id, version.id), {}, format="json"
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.json()
            assert resp.json()["message"] == KB_NOT_FOUND
            agent.refresh_from_db()
            assert agent.knowledge_base_id is None
            assert agent.agent_name == "WS A Original"

        _set_snapshot_kb(version, str(ws_a_kb.id), agent_name="WS A Restored")
        ok = auth_client.post(_restore_url(agent.id, version.id), {}, format="json")
        assert ok.status_code == status.HTTP_200_OK, ok.json()
        agent.refresh_from_db()
        assert agent.knowledge_base_id == ws_a_kb.id
        assert agent.agent_name == "WS A Restored"
    finally:
        auth_client.set_workspace(workspace)


def test_model_restore_enforces_explicit_scope_without_request_context(
    user, organization, workspace
):
    other_ws = Workspace.objects.create(
        name="Isolated Workspace",
        organization=organization,
        is_active=True,
        is_default=False,
        created_by=user,
    )
    own_kb = _create_kb(organization, name="Model Own KB", workspace=workspace)
    other_ws_kb = _create_kb(organization, name="Model Other WS KB", workspace=other_ws)
    foreign_org = Organization.objects.create(name="Model Foreign Org")
    foreign_kb = _create_kb(foreign_org, name="Model Foreign KB", workspace=None)

    agent, version = _create_agent_and_version(
        organization, workspace, name="Model Original"
    )

    # Even with ambient workspace context cleared or pointing elsewhere,
    # explicit organization/workspace scoping rejects inaccessible KBs and
    # accepts the explicit workspace's own KB.
    clear_workspace_context()
    for blocked in (other_ws_kb.id, foreign_kb.id, uuid.uuid4(), 12345):
        raw_kb = str(blocked) if isinstance(blocked, uuid.UUID) else blocked
        _set_snapshot_kb(version, raw_kb)
        with pytest.raises(ValueError) as exc_info:
            version.restore_from_snapshot(
                organization_id=organization.id, workspace=workspace
            )
        assert str(exc_info.value) == KB_NOT_FOUND
        agent.refresh_from_db()
        assert agent.knowledge_base_id is None
        assert agent.agent_name == "Model Original"

    _set_snapshot_kb(version, str(own_kb.id), agent_name="Model Restored")
    with workspace_context(other_ws, organization=organization):
        restored = version.restore_from_snapshot(
            organization_id=organization.id, workspace=workspace
        )
    assert restored.knowledge_base_id == own_kb.id
    assert restored.agent_name == "Model Restored"

    # Legacy null-workspace restore accepts only null-workspace KBs in the same org.
    legacy_kb = _create_kb(organization, name="Legacy Only KB", workspace=None)
    legacy_agent, legacy_version = _create_agent_and_version(
        organization, None, name="Legacy Original"
    )
    clear_workspace_context()
    for blocked_id in (str(own_kb.id), str(other_ws_kb.id), str(foreign_kb.id)):
        _set_snapshot_kb(legacy_version, blocked_id, agent_name="Legacy Blocked")
        with pytest.raises(ValueError) as exc_info:
            legacy_version.restore_from_snapshot(
                organization_id=organization.id, workspace=None
            )
        assert str(exc_info.value) == KB_NOT_FOUND
        legacy_agent.refresh_from_db()
        assert legacy_agent.knowledge_base_id is None

    _set_snapshot_kb(legacy_version, str(legacy_kb.id), agent_name="Legacy Restored")
    restored_legacy = legacy_version.restore_from_snapshot(
        organization_id=organization.id, workspace=None
    )
    assert restored_legacy.knowledge_base_id == legacy_kb.id
    assert restored_legacy.agent_name == "Legacy Restored"

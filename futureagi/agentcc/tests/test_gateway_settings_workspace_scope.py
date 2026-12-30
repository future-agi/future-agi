"""Organization settings remain visible when the selected workspace changes."""

import pytest

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccOrgConfig, AgentccProject
from agentcc.models.custom_property import AgentccCustomPropertySchema


@pytest.fixture
def other_workspace(user):
    return Workspace.objects.create(
        name="Second workspace",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.mark.django_db
def test_custom_property_created_in_nondefault_workspace_can_be_managed(
    auth_client,
    user,
    workspace,
    other_workspace,
):
    auth_client.set_workspace(other_workspace)
    url = "/agentcc/custom-properties/"
    created = auth_client.post(
        url,
        {
            "name": "ledger_reference",
            "property_type": "string",
            "required": True,
        },
        format="json",
    )
    assert created.status_code == 200, created.content
    schema_id = created.json()["result"]["id"]
    # Neither soft-deleted rows nor another organization's settings may leak.
    peer = Organization.objects.create(name="Unrelated organization")
    AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=peer,
        name="peer_secret",
        property_type="string",
    )
    AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=user.organization,
        name="deleted_property",
        deleted=True,
    )
    for selected in (other_workspace, workspace):
        auth_client.set_workspace(selected)
        listed = auth_client.get(url)
        assert listed.status_code == 200, listed.content
        assert [p["id"] for p in listed.json()["result"]] == [schema_id]
        assert auth_client.get(f"{url}{schema_id}/").status_code == 200
        validation = auth_client.post(
            f"{url}validate/", {"properties": {}}, format="json"
        )
        assert validation.json()["result"]["valid"] is False
    auth_client.set_workspace(other_workspace)
    edited = auth_client.patch(
        f"{url}{schema_id}/", {"description": "Visible and editable"}, format="json"
    )
    assert edited.status_code == 200, edited.content
    assert edited.json()["result"]["description"] == "Visible and editable"
    assert auth_client.delete(f"{url}{schema_id}/").status_code == 200
    assert auth_client.get(url).json()["result"] == []


@pytest.mark.django_db
def test_org_config_history_lists_and_retrieves_every_workspace_version(
    auth_client,
    user,
    workspace,
    other_workspace,
):
    versions = [
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            workspace=owner,
            version=version,
            is_active=version == 3,
        )
        for version, owner in enumerate((workspace, other_workspace, workspace), 1)
    ]
    peer = Organization.objects.create(name="Other org")
    foreign = AgentccOrgConfig.no_workspace_objects.create(organization=peer, version=1)
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=4,
        deleted=True,
    )
    url = "/agentcc/org-configs/"
    for selected in (workspace, other_workspace):
        auth_client.set_workspace(selected)
        first = auth_client.get(url, {"limit": 2}).json()
        assert [v["version"] for v in first["result"]] == [3, 2]
        assert first["next_before_version"] == 2
        last = auth_client.get(url, {"limit": 2, "before_version": 2}).json()
        assert [v["version"] for v in last["result"]] == [1]
        assert "next_before_version" not in last
        for version in versions:
            assert auth_client.get(f"{url}{version.id}/").status_code == 200
        assert auth_client.get(f"{url}{foreign.id}/").status_code == 404


@pytest.mark.django_db
def test_project_properties_still_require_their_workspace(
    auth_client,
    user,
    workspace,
    other_workspace,
):
    project = AgentccProject.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Workspace project",
    )
    prop = AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=user.organization,
        project=project,
        name="project_property",
    )
    url = "/agentcc/custom-properties/"
    auth_client.set_workspace(other_workspace)
    assert auth_client.get(url).json()["result"] == []
    assert auth_client.get(f"{url}{prop.id}/").status_code == 404
    assert (
        auth_client.patch(
            f"{url}{prop.id}/", {"description": "No access"}, format="json"
        ).status_code
        == 404
    )
    assert auth_client.delete(f"{url}{prop.id}/").status_code == 404
    auth_client.set_workspace(workspace)
    assert [
        p["id"]
        for p in auth_client.get(url, {"project_id": project.id}).json()["result"]
    ] == [str(prop.id)]


@pytest.mark.django_db
@pytest.mark.parametrize("resource", ["org-configs", "custom-properties"])
def test_other_organization_rows_cannot_be_edited(auth_client, resource):
    peer = Organization.objects.create(name="Peer organization")
    if resource == "org-configs":
        row = AgentccOrgConfig.no_workspace_objects.create(organization=peer, version=1)
    else:
        row = AgentccCustomPropertySchema.no_workspace_objects.create(
            organization=peer, name="peer_property"
        )
    url = f"/agentcc/{resource}/{row.id}/"
    assert auth_client.get(url).status_code == 404
    # Org-config DELETE uses its existing generic 400 refusal envelope.
    assert auth_client.delete(url).status_code == (
        400 if resource == "org-configs" else 404
    )
    row.refresh_from_db()
    assert not row.deleted

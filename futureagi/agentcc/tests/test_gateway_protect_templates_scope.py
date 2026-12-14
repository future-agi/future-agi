import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.views.gateway import AgentccGatewayViewSet
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _seed_protect_template(
    *,
    name: str,
    eval_id: int,
    description: str,
    owner: str = OwnerChoices.SYSTEM.value,
    organization=None,
    workspace=None,
    deleted: bool = False,
) -> EvalTemplate:
    """Create a template row and store its exact tenant columns directly."""
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        eval_id=eval_id,
        description=description,
        owner=OwnerChoices.SYSTEM.value,
    )
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(
        owner=owner,
        organization=organization,
        workspace=workspace,
        deleted=deleted,
    )
    template.refresh_from_db()
    return template


def test_protect_templates_scopes_system_templates_to_caller_tenant(
    auth_client, user, organization, workspace
):
    other_org = Organization.objects.create(name="Protect Other Org")
    other_ws = Workspace.objects.create(
        name="Protect Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    sibling_ws = Workspace.objects.create(
        name="Protect Sibling Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )

    builtin = _seed_protect_template(
        name="toxicity",
        eval_id=910101,
        description="global-builtin-toxicity",
    )
    own_org_level = _seed_protect_template(
        name="bias_detection",
        eval_id=910102,
        description="own-org-level-bias",
        organization=organization,
    )
    own_workspace = _seed_protect_template(
        name="prompt_injection",
        eval_id=910103,
        description="own-workspace-prompt-injection",
        organization=organization,
        workspace=workspace,
    )

    hidden = [
        _seed_protect_template(
            name="toxicity",
            eval_id=910201,
            description="foreign-org-level-system",
            organization=other_org,
        ),
        _seed_protect_template(
            name="bias_detection",
            eval_id=910202,
            description="foreign-workspace-system",
            organization=other_org,
            workspace=other_ws,
        ),
        _seed_protect_template(
            name="prompt_injection",
            eval_id=910203,
            description="sibling-workspace-system",
            organization=organization,
            workspace=sibling_ws,
        ),
        _seed_protect_template(
            name="data_privacy_compliance",
            eval_id=910204,
            description="orgless-workspace-system",
            workspace=other_ws,
        ),
        _seed_protect_template(
            name="protect_flash",
            eval_id=910205,
            description="deleted-builtin-system",
            deleted=True,
        ),
        _seed_protect_template(
            name="toxicity",
            eval_id=910206,
            description="deleted-own-org-system",
            organization=organization,
            deleted=True,
        ),
        _seed_protect_template(
            name="toxicity",
            eval_id=910207,
            description="own-user-owned-template",
            owner=OwnerChoices.USER.value,
            organization=organization,
            workspace=workspace,
        ),
    ]

    response = auth_client.get("/agentcc/gateways/protect-templates/")

    assert response.status_code == 200, response.json()
    rows = response.json()["result"]
    by_eval_id = {row["eval_id"]: row for row in rows}
    assert by_eval_id[builtin.eval_id] == {
        "eval_id": builtin.eval_id,
        "name": "toxicity",
        "description": "global-builtin-toxicity",
    }
    assert by_eval_id[own_org_level.eval_id] == {
        "eval_id": own_org_level.eval_id,
        "name": "bias_detection",
        "description": "own-org-level-bias",
    }
    assert by_eval_id[own_workspace.eval_id] == {
        "eval_id": own_workspace.eval_id,
        "name": "prompt_injection",
        "description": "own-workspace-prompt-injection",
    }
    for row in hidden:
        assert row.eval_id not in by_eval_id
        assert all(item["description"] != row.description for item in rows)


def test_protect_templates_uses_active_request_organization(user, organization):
    org_b = Organization.objects.create(name="Protect Second Org")
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    workspace_b = Workspace.objects.create(
        name="Protect Second Workspace",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace_b,
        user=user,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=membership,
        is_active=True,
    )

    builtin = _seed_protect_template(
        name="protect_flash",
        eval_id=910301,
        description="active-org-global-builtin",
    )
    org_a_only = _seed_protect_template(
        name="toxicity",
        eval_id=910302,
        description="primary-org-system-template",
        organization=organization,
    )
    org_b_only = _seed_protect_template(
        name="bias_detection",
        eval_id=910303,
        description="secondary-org-system-template",
        organization=org_b,
    )

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace_b)
    try:
        response = client.get("/agentcc/gateways/protect-templates/")
    finally:
        client.stop_workspace_injection()

    assert response.status_code == 200, response.json()
    returned_ids = {row["eval_id"] for row in response.json()["result"]}
    assert builtin.eval_id in returned_ids
    assert org_b_only.eval_id in returned_ids
    assert org_a_only.eval_id not in returned_ids


@pytest.mark.parametrize("case", ["no-org", "no-workspace", "mismatched-workspace"])
def test_protect_templates_falls_back_to_builtins_when_scope_incomplete(
    user, organization, workspace, case
):
    other_org = Organization.objects.create(name="Protect Mismatch Org")
    other_ws = Workspace.objects.create(
        name="Protect Mismatch Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )

    builtin = _seed_protect_template(
        name="toxicity",
        eval_id=910401,
        description="incomplete-scope-builtin",
    )
    own_org_template = _seed_protect_template(
        name="bias_detection",
        eval_id=910402,
        description="incomplete-scope-own-org",
        organization=organization,
    )
    other_org_template = _seed_protect_template(
        name="prompt_injection",
        eval_id=910403,
        description="incomplete-scope-other-org",
        organization=other_org,
    )

    request = APIRequestFactory().get("/agentcc/gateways/protect-templates/")
    force_authenticate(request, user=user)
    if case == "no-org":
        request.organization = None
        request.workspace = workspace
    elif case == "no-workspace":
        request.organization = organization
        request.workspace = None
    else:
        request.organization = organization
        request.workspace = other_ws

    view = AgentccGatewayViewSet.as_view({"get": "protect_templates"})
    response = view(request)

    assert response.status_code == 200, response.data
    returned_ids = {row["eval_id"] for row in response.data["result"]}
    assert builtin.eval_id in returned_ids
    assert own_org_template.eval_id not in returned_ids
    assert other_org_template.eval_id not in returned_ids

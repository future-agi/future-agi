"""Workspace roles on context bindings: admins change them, every role reads them."""

import pytest
from django.urls import include, path

from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.skills_hub import HubSkill
from model_hub.models.skills_hub_v12 import HubSkillContextBinding
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from model_hub.services.skills_hub.v12.consumers import list_bindings, update_binding
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]
urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub"))]
BASE = "/model-hub/skills/contexts/"
TARGET = {
    "name": "Synthetic runtime",
    "kind": "runtime",
    "selector": {"label": "production"},
    "update_mode": "new_thread",
    "profile": "synthetic",
    "profile_version": "1",
    "repository": None,
    "expected_report_interval_seconds": 60,
}
CHANGED = {**TARGET, "selector": {"label": "staging"}}
ROLES = {
    "workspace_admin": (
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    ),
    "member": (
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    ),
    "viewer": (
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    ),
}


@pytest.fixture(autouse=True)
def routes(settings):
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]


@pytest.fixture
def user_with_role(organization, workspace, user):
    def make(role):
        if role == "organization_owner":
            return user
        org_role, org_level, ws_role, ws_level = ROLES[role]
        return _make_workspace_user(
            organization,
            workspace,
            org_role=org_role,
            org_level=org_level,
            ws_role=ws_role,
            ws_level=ws_level,
            prefix="context-binding",
        )

    return make


@pytest.fixture
def binding(organization, workspace):
    context = HubSkill.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        kind="agent_context",
        name="binding-roles-context",
        description="Synthetic standing policy",
    )
    return HubSkillContextBinding.objects.create(
        organization=organization, workspace=workspace, context=context, **TARGET
    )


def principal_for(user, binding):
    scope = SkillScope(binding.organization_id, binding.workspace_id)
    return SkillPrincipal(scope, user.pk, None, "human")


def assert_target_unchanged(binding):
    binding.refresh_from_db()
    assert binding.selector == TARGET["selector"]
    assert binding.revision == 1
    assert binding.retired_at is None


@pytest.mark.parametrize("role", ["organization_owner", "workspace_admin"])
def test_admins_change_and_retire_a_binding(user_with_role, workspace, binding, role):
    client = sign_in(user_with_role(role), workspace=workspace)
    url = BASE + f"bindings/{binding.pk}/"

    changed = client.patch(url, {"revision": 1, "binding": CHANGED}, format="json")
    assert changed.status_code == 200, changed.data
    binding.refresh_from_db()
    assert binding.selector == CHANGED["selector"]
    assert binding.revision == 2

    retired = client.delete(url, {"revision": 2}, format="json")
    assert retired.status_code == 204, retired.data
    binding.refresh_from_db()
    assert binding.revision == 3
    assert binding.retired_at is not None


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_members_and_viewers_read_a_binding_and_admins_maintain_it(
    user_with_role, workspace, binding, role
):
    client = sign_in(user_with_role(role), workspace=workspace)
    url = BASE + f"bindings/{binding.pk}/"

    changed = client.patch(url, {"revision": 1, "binding": CHANGED}, format="json")
    assert changed.status_code == 403, changed.data
    assert_target_unchanged(binding)
    retired = client.delete(url, {"revision": 1}, format="json")
    assert retired.status_code == 403, retired.data
    assert_target_unchanged(binding)

    listed = client.get(BASE + f"{binding.context_id}/bindings/")
    assert listed.status_code == 200, listed.data
    rows = listed.data["result"]["results"]
    assert [str(row["id"]) for row in rows] == [str(binding.pk)]


@pytest.mark.parametrize(
    ("role", "code"),
    [
        ("member", "credential_operation_forbidden"),
        ("viewer", "permission_denied"),
    ],
)
@pytest.mark.parametrize("request_body", [CHANGED, None], ids=["change", "retire"])
def test_service_names_the_role_a_binding_change_needs(
    user_with_role, binding, role, code, request_body
):
    principal = principal_for(user_with_role(role), binding)
    with pytest.raises(SkillsHubError) as error:
        update_binding(
            principal=principal,
            binding_id=binding.pk,
            revision=1,
            request=request_body,
        )
    assert error.value.status == 403
    assert error.value.code == code
    assert_target_unchanged(binding)
    listed = list_bindings(principal=principal, context_id=binding.context_id)
    assert listed["count"] == 1

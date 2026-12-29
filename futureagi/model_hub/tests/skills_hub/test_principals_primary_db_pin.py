"""Primary-database pinning tests for Skills workspace membership checks."""

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.principals import (
    effective_scope_level,
    require_scope_access,
    require_valid_scope,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)

_REPLICA_AUTH_MODELS = [
    "User",
    "OrgApiKey",
    "OrganizationMembership",
    "Workspace",
    "WorkspaceMembership",
]


@pytest.fixture(autouse=True)
def _reset_workspace_context():
    yield
    clear_workspace_context()


def _make_principal(*, kind: str):
    org = make_organization()
    member = add_user(org, level=Level.VIEWER)
    key = make_key(org, member, key_type="user", user=member)
    workspace = key.workspace
    grant = create_workspace_membership(
        workspace=workspace,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
    )
    scope = SkillScope(organization_id=org.pk, workspace_id=workspace.pk)
    if kind == "human":
        principal = SkillPrincipal(
            scope=scope, user_id=member.pk, api_key_id=None, kind="human"
        )
    else:
        principal = SkillPrincipal(
            scope=scope, user_id=member.pk, api_key_id=key.pk, kind="user_key"
        )
    return org, member, workspace, key, grant, principal


@pytest.mark.parametrize("kind", ["human", "user_key"])
def test_skills_workspace_membership_revocation_reads_primary_during_replica_lag(
    kind,
    lagging_replica,  # noqa: F811
    settings,
):
    _org, _member, _workspace, _key, grant, principal = _make_principal(kind=kind)
    settings.READ_REPLICA_OPT_IN = list(_REPLICA_AUTH_MODELS)
    lagging_replica.freeze()

    with lagging_replica.capture() as replica_queries:
        require_scope_access(principal=principal, write=True)
    assert len(replica_queries) == 0

    grant_rows = WorkspaceMembership.no_workspace_objects.filter(pk=grant.pk)
    grant_rows.using("default").update(is_active=False)
    assert grant_rows.using(lagging_replica.alias).get().is_active

    with lagging_replica.capture() as replica_queries:
        with pytest.raises(SkillsHubError) as level_exc:
            effective_scope_level(principal=principal)
        with pytest.raises(SkillsHubError) as access_exc:
            require_scope_access(principal=principal, write=False)
    assert level_exc.value.status == 403
    assert level_exc.value.code == "access_revoked"
    assert access_exc.value.status == 403
    assert len(replica_queries) == 0


@pytest.mark.parametrize("kind", ["human", "user_key"])
def test_skills_workspace_membership_downgrade_refuses_write_on_primary(
    kind,
    lagging_replica,  # noqa: F811
    settings,
):
    _org, _member, _workspace, _key, grant, principal = _make_principal(kind=kind)
    settings.READ_REPLICA_OPT_IN = list(_REPLICA_AUTH_MODELS)
    lagging_replica.freeze()

    grant_rows = WorkspaceMembership.no_workspace_objects.filter(pk=grant.pk)
    grant_rows.using("default").update(
        level=Level.WORKSPACE_VIEWER,
        role=Level.to_ws_role(Level.WORKSPACE_VIEWER),
    )
    replica_grant = grant_rows.using(lagging_replica.alias).get()
    assert replica_grant.level == Level.WORKSPACE_MEMBER

    with lagging_replica.capture() as replica_queries:
        require_scope_access(principal=principal, write=False)
        with pytest.raises(SkillsHubError) as exc:
            require_scope_access(principal=principal, write=True)
    assert exc.value.status == 403
    assert exc.value.code == "permission_denied"
    assert len(replica_queries) == 0


def test_skills_revoked_key_org_membership_and_workspace_read_primary(
    lagging_replica,  # noqa: F811
    settings,
):
    org, member, workspace, key, _grant, principal = _make_principal(kind="user_key")
    settings.READ_REPLICA_OPT_IN = list(_REPLICA_AUTH_MODELS)
    lagging_replica.freeze()

    # Disabling the API key on primary must revoke key-based Skills access.
    key_rows = OrgApiKey.no_workspace_objects.filter(pk=key.pk)
    key_rows.using("default").update(enabled=False)
    assert key_rows.using(lagging_replica.alias).get().enabled
    with lagging_replica.capture() as replica_queries:
        with pytest.raises(SkillsHubError) as key_exc:
            require_scope_access(principal=principal, write=False)
    assert key_exc.value.status == 403
    assert len(replica_queries) == 0

    # Deleting organization membership on primary must revoke human Skills access.
    human_principal = SkillPrincipal(
        scope=principal.scope, user_id=member.pk, api_key_id=None, kind="human"
    )
    memberships = OrganizationMembership.all_objects.filter(
        user=member, organization=org
    )
    memberships.using("default").delete()
    assert memberships.using(lagging_replica.alias).exists()
    with lagging_replica.capture() as replica_queries:
        with pytest.raises(SkillsHubError) as org_exc:
            effective_scope_level(principal=human_principal)
    assert org_exc.value.status == 403
    assert len(replica_queries) == 0

    # Deactivating the workspace on primary must fail scope validation.
    ws_rows = Workspace.no_workspace_objects.filter(pk=workspace.pk)
    ws_rows.using("default").update(is_active=False)
    assert ws_rows.using(lagging_replica.alias).get().is_active
    with lagging_replica.capture() as replica_queries:
        with pytest.raises(SkillsHubError) as ws_exc:
            require_valid_scope(scope=principal.scope)
    assert ws_exc.value.status == 403
    assert ws_exc.value.code == "workspace_required"
    assert len(replica_queries) == 0

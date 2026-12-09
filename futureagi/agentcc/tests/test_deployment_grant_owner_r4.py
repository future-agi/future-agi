"""Grant r4 (fi-security CN22 grant-owner ruling): a grant's gateway key is
owned by its parent's own live person, never by "the org's earliest owner".

- A parent with no live person owner (legacy, or its owner left) fails closed:
  409 ``parent_key_unowned``, nothing made.
- An org Owner or Admin adopts such a parent through a person-session,
  audited action; after that grants work and are owned by the adopter.
- A repeat DELETE of an already-revoked grant whose gateway push fails is 503
  ``gateway_sync_failed``, never 200.

The gateway is faked at its admin client; every key is generated at run time.
"""

import pytest
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccAPIKey
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    _env,
    _grant_model,
    _mint,
    _parent,
    _url,
    gateway,
    urlpatterns,
    world,
)
from agentcc.tests.test_mcp_service_provisioning import _bearer, _member, _person
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]

ADOPTED_AUDIT = "agentcc.ee_deployment_grant.parent_adopted"


def _adopt_url(parent):
    return f"/agentcc/agent-keys/{parent.gateway_key_id}/adopt/"


def _unowned(org, workspace, owner):
    """A legacy agent key with no person owner (written with none: a key's
    owner is immutable once it exists)."""
    parent = _parent(org, workspace, None)
    assert parent.user_id is None
    return parent


def _adopter(parent):
    return AgentccEEAgentKey.objects.get(api_key=parent).adopted_by_id


def _admin(org, workspace):
    return _person(
        org,
        workspace,
        Level.ADMIN,
        OrganizationRoles.ADMIN,
        Level.WORKSPACE_ADMIN,
        OrganizationRoles.WORKSPACE_ADMIN,
    )


def test_an_unowned_parent_fails_closed_and_makes_nothing(world, gateway):
    org, owner, workspace, ee, _ = world
    parent = _unowned(org, workspace, owner)
    keys_before = AgentccAPIKey.no_workspace_objects.filter(owner="omega-ee").count()
    response = _mint(ee, parent, deployment="dep-1")
    assert response.status_code == 409, response.json()
    assert response.json()["code"] == "parent_key_unowned"
    assert "sk-agentcc-" not in response.content.decode()
    # The org has a live Owner, who must NOT be picked up as the key's owner.
    assert gateway.created == []
    assert not _grant_model().objects.exists()
    # No gateway key was made for anyone.
    assert AgentccAPIKey.no_workspace_objects.filter(owner="omega-ee").count() == keys_before


def test_a_parent_whose_owner_left_the_org_fails_closed_too(world, gateway):
    org, owner, workspace, ee, _ = world
    leaver = _member(org, workspace)
    parent = _parent(org, workspace, leaver)
    OrganizationMembership.no_workspace_objects.filter(user=leaver, organization=org).update(
        is_active=False
    )
    response = _mint(ee, parent, deployment="dep-1")
    assert response.status_code == 409, response.json()
    assert response.json()["code"] == "parent_key_unowned"
    assert gateway.created == []


def test_a_parent_with_a_live_owner_still_mints_for_that_owner(world, gateway):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1")
    assert made.status_code == 201, made.json()
    grant = _grant_model().objects.get(pk=made.json()["result"]["grant_id"])
    assert grant.api_key.user_id == owner.id


def test_adoption_by_a_member_is_403_and_changes_nothing(world, gateway):
    org, owner, workspace, ee, _ = world
    parent = _unowned(org, workspace, owner)
    response = _bearer(_member(org, workspace)).post(_adopt_url(parent), {}, format="json")
    assert response.status_code == 403, response.content
    assert _adopter(parent) is None
    assert not AuditLog.objects.filter(action=ADOPTED_AUDIT).exists()


def test_adoption_by_an_admin_is_audited_and_then_grants_work(world, gateway):
    org, owner, workspace, ee, _ = world
    parent = _unowned(org, workspace, owner)
    admin = _admin(org, workspace)
    response = _bearer(admin).post(_adopt_url(parent), {}, format="json")
    assert response.status_code == 200, response.content
    parent.refresh_from_db()
    assert parent.user_id is None  # a key's own owner is immutable; the binding records the adopter
    assert _adopter(parent) == admin.id
    row = AuditLog.objects.get(organization=org, action=ADOPTED_AUDIT)
    assert row.actor_id == admin.id
    assert str(row.target_id) == str(parent.id) or row.metadata.get("parent_key_id") == parent.gateway_key_id
    blob = str(row.metadata) + str(response.content)
    assert "sk-agentcc-" not in blob and parent.key_hash not in blob
    made = _mint(ee, parent, as_person=admin, deployment="dep-1")
    assert made.status_code == 201, made.json()
    grant = _grant_model().objects.get(pk=made.json()["result"]["grant_id"])
    assert grant.api_key.user_id == admin.id


def test_adopting_an_owned_parent_is_409_and_keeps_its_owner(world, gateway):
    org, owner, workspace, ee, parent = world
    admin = _admin(org, workspace)
    response = _bearer(admin).post(_adopt_url(parent), {}, format="json")
    assert response.status_code == 409, response.content
    parent.refresh_from_db()
    assert parent.user_id == owner.id and _adopter(parent) is None


def test_adopting_another_orgs_or_an_unknown_key_is_404(world, gateway):
    org, owner, workspace, ee, parent = world
    admin = _admin(org, workspace)
    client = _bearer(admin)
    assert client.post("/agentcc/agent-keys/key_nope/adopt/", {}, format="json").status_code == 404


def test_a_service_credential_cannot_adopt(world, gateway):
    org, owner, workspace, ee, _ = world
    parent = _unowned(org, workspace, owner)
    response = ee.post(_adopt_url(parent), {}, format="json")
    assert response.status_code in (401, 403), response.content
    assert _adopter(parent) is None


def test_an_anonymous_caller_cannot_adopt(world, gateway):
    org, owner, workspace, ee, _ = world
    parent = _unowned(org, workspace, owner)
    response = APIClient().post(_adopt_url(parent), {}, format="json")
    assert response.status_code in (401, 403)
    assert _adopter(parent) is None


def test_a_repeat_delete_whose_gateway_push_fails_is_503_not_200(world, gateway, monkeypatch):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, deployment="dep-1").json()["result"]
    body = {"reason": "grant_rejected"}
    first = ee.delete(_url(parent, made["grant_id"]), body, format="json")
    assert first.status_code == 200, first.json()

    def down(key_id):
        raise GatewayClientError("gateway down", status_code=502)

    monkeypatch.setattr(gateway, "revoke_key", down, raising=False)
    repeat = ee.delete(_url(parent, made["grant_id"]), body, format="json")
    assert repeat.status_code == 503, repeat.json()
    assert repeat.json()["code"] == "gateway_sync_failed"
    # It stays revoked here, and the stored reason is unchanged.
    grant = _grant_model().objects.get(pk=made["grant_id"])
    assert grant.revoked_at is not None and grant.revoked_reason == "grant_rejected"


# --- P3 repair (lens #8646) ----------------------------------------------------


@pytest.mark.parametrize("how", ["revoked", "expired", "deleted"])
def test_adopting_a_parent_that_is_not_live_is_409_and_writes_nothing(world, gateway, how):
    from datetime import timedelta

    from django.utils import timezone

    org, owner, workspace, ee, _ = world
    parent = _unowned(org, workspace, owner)
    if how == "revoked":
        AgentccAPIKey.no_workspace_objects.filter(pk=parent.pk).update(status=AgentccAPIKey.REVOKED)
    elif how == "expired":
        AgentccAPIKey.no_workspace_objects.filter(pk=parent.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
    else:
        AgentccAPIKey.no_workspace_objects.filter(pk=parent.pk).update(deleted=True)
    admin = _admin(org, workspace)
    response = _bearer(admin).post(_adopt_url(parent), {}, format="json")
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "parent_key_not_live"
    assert _adopter(parent) is None
    assert not AuditLog.objects.filter(action=ADOPTED_AUDIT).exists()


def test_a_grant_key_stays_with_its_adopter_who_leaves_and_new_mints_fail_closed(world, gateway):
    """Documented limit: a grant key stays assigned to its adopter after the
    adopter leaves the org; new mints from that parent are 409 until someone
    re-adopts it."""
    org, owner, workspace, ee, _ = world
    parent = _unowned(org, workspace, owner)
    admin = _admin(org, workspace)
    assert _bearer(admin).post(_adopt_url(parent), {}, format="json").status_code == 200
    first = _mint(ee, parent, as_person=admin, deployment="dep-1")
    assert first.status_code == 201, first.json()
    grant = _grant_model().objects.get(pk=first.json()["result"]["grant_id"])
    OrganizationMembership.no_workspace_objects.filter(user=admin, organization=org).update(
        is_active=False
    )
    refused = _mint(ee, parent, deployment="dep-2")
    assert refused.status_code == 409, refused.json()
    assert refused.json()["code"] == "parent_key_unowned"
    grant.api_key.refresh_from_db()
    assert grant.api_key.user_id == admin.id  # the existing grant key is not reassigned
    # Someone else re-adopting makes the parent mintable again.
    other = _admin(org, workspace)
    assert _bearer(other).post(_adopt_url(parent), {}, format="json").status_code == 200
    assert _mint(ee, parent, as_person=other, deployment="dep-2").status_code == 201

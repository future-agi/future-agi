"""The deployment-grant mint turns ON only behind a person.

POST agent-keys/<parent>/grants/ needs EE's service credential AND the host assertion
(``X-Host-Assertion``, purpose ``agentcc.deployment_grants.mint``) of the live,
signed-in Owner or Admin who starts it. The assertion is verified like the managed-tools
write's (RS256/kid, issuer, audience, lifetime, session-bound, purpose checked before the
jti is spent, single use in the database). The grant key is owned by that person, who
must be the parent's live owner or its live adopter. The ownerless agent-key mint stays
behind ``broker_enabled()``.

Every key, secret and assertion is generated at run time.
"""

import secrets

import pytest
from django.urls import include, path

from accounts.models import User
from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccUsedAssertion
from agentcc.models.mcp_service_provisioning import (
    AgentccEEAgentKey,
    AgentccEEServiceCredential,
)
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.tests import grant_mint_support as _grant_mint_support
from agentcc.tests import test_deployment_grants as _test_deployment_grants
from agentcc.tests.grant_mint_support import (  # noqa: F401  (fixtures and helpers)
    ASSERTION_HEADER,
    PURPOSE,
    person_assertion,
)
from agentcc.tests.test_deployment_grants import (  # noqa: F401  (fixtures and helpers)
    _grant_model,
    _idem,
    _org,
    _parent,
    _url,
)
from agentcc.tests.test_mcp_service_provisioning import _client
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

# Shared fixtures, bound by name so pytest finds them in this module.
grant_signer = _grant_mint_support.grant_signer
gateway = _test_deployment_grants.gateway

urlpatterns = [
    path("agentcc/", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("tfc.urls")),
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]


@pytest.fixture(autouse=True)
def _env(monkeypatch, settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    # The ownerless agent-key mint is OFF, and the grant mint does not depend on it.
    monkeypatch.setattr(provisioning, "broker_enabled", lambda: False)


def _ee(org, owner):
    """EE's client with its service credential and nothing else (no assertion)."""
    secret = secrets.token_urlsafe(32)
    credential = AgentccEEServiceCredential.objects.create(
        organization=org,
        api_key=provisioning.SERVICE_API_KEY_PREFIX + secrets.token_hex(16),
        secret_hash=provisioning._secret_hash(secret),
        created_by=owner,
    )
    return _client(credential.api_key, secret), credential


@pytest.fixture
def world(gateway):
    org, owner, workspace = _org()
    ee, credential = _ee(org, owner)
    parent = _parent(org, workspace, owner)
    return org, owner, workspace, ee, parent


def _post(ee, parent, assertion=None, **body):
    body.setdefault("deployment", "dep-1")
    extra = {ASSERTION_HEADER: assertion} if assertion else {}
    return ee.post(
        _url(parent), body, format="json", HTTP_IDEMPOTENCY_KEY=_idem(), **extra
    )


def _admin(org, level=Level.ADMIN, role=OrganizationRoles.ADMIN, **kw):
    person = User.objects.create_user(
        email=f"gm-{secrets.token_hex(4)}@futureagi.com",
        password=secrets.token_urlsafe(16),
        name="Grant Person",
        organization=org,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=person, organization=org, role=role, level=level, is_active=True, **kw
    )
    return person


def test_the_service_credential_alone_is_403_and_makes_nothing(world, gateway):
    org, owner, workspace, ee, parent = world
    created = len(gateway.created)
    response = _post(ee, parent)
    assert response.status_code == 403, response.content
    assert response.json()["code"] == "admin_attestation_required"
    assert len(gateway.created) == created
    assert _grant_model().objects.count() == 0


def test_a_valid_assertion_mints_a_key_owned_by_that_person_shown_once(
    world, gateway, grant_signer
):
    org, owner, workspace, ee, parent = world
    token = person_assertion(grant_signer, owner, org, workspace)
    response = _post(ee, parent, token, revision=2)
    assert response.status_code == 201, response.content
    result = response.json()["result"]
    assert result["key"].startswith("sk-agentcc-")
    grant = _grant_model().objects.get(pk=result["grant_id"])
    assert grant.api_key.user_id == owner.id
    # Shown once: neither the list nor the stored row carries it.
    listed = ee.get(_url(parent))
    assert listed.status_code == 200
    assert result["key"] not in listed.content.decode()
    assert "key" not in listed.json()["result"]["grants"][0]
    assert result["key"] not in repr(grant.api_key.__dict__)


def test_an_assertion_for_another_org_is_refused_and_makes_nothing(
    world, gateway, grant_signer
):
    org, owner, workspace, ee, parent = world
    other_org, other_owner, other_workspace = _org("Other")
    token = person_assertion(grant_signer, other_owner, other_org, other_workspace)
    created = len(gateway.created)
    response = _post(ee, parent, token)
    assert response.status_code == 401, response.content
    assert len(gateway.created) == created
    assert _grant_model().objects.count() == 0


def test_the_wrong_purpose_is_403_and_does_not_spend_the_jti(
    world, gateway, grant_signer
):
    org, owner, workspace, ee, parent = world
    wrong = person_assertion(
        grant_signer,
        owner,
        org,
        workspace,
        purpose="agentcc.managed_tools.write",
    )
    refused = _post(ee, parent, wrong)
    assert refused.status_code == 403, refused.content
    assert refused.json()["code"] == "assertion_purpose_mismatch"
    assert AgentccUsedAssertion.objects.count() == 0
    # The same assertion, spent at the verb it was issued for, is still fresh.
    settings_url = f"/agentcc/managed-tools/settings/?workspace={workspace.pk}"
    ok = ee.put(
        settings_url, {"enabled": False}, format="json", **{ASSERTION_HEADER: wrong}
    )
    assert ok.status_code == 200, ok.content
    assert AgentccUsedAssertion.objects.count() == 1
    # And two mints with the right purpose each spend their own.
    for _ in range(2):
        right = person_assertion(grant_signer, owner, org, workspace)
        assert _post(ee, parent, right, deployment=f"dep-{_}").status_code == 201


def test_an_inactive_person_is_403(world, gateway, grant_signer):
    org, owner, workspace, ee, parent = world
    gone = _admin(org)
    token = person_assertion(grant_signer, gone, org, workspace, role="admin")
    OrganizationMembership.no_workspace_objects.filter(user=gone).update(
        is_active=False
    )
    created = len(gateway.created)
    response = _post(ee, parent, token)
    assert response.status_code == 403, response.content
    assert len(gateway.created) == created


def test_a_person_without_owner_or_admin_rights_is_403(world, gateway, grant_signer):
    org, owner, workspace, ee, parent = world
    member = _admin(org, level=Level.VIEWER, role=OrganizationRoles.MEMBER)
    token = person_assertion(grant_signer, member, org, workspace, role="member")
    response = _post(ee, parent, token)
    assert response.status_code == 403, response.content
    assert _grant_model().objects.count() == 0


def test_a_replayed_assertion_is_401(world, gateway, grant_signer):
    org, owner, workspace, ee, parent = world
    token = person_assertion(grant_signer, owner, org, workspace)
    assert _post(ee, parent, token).status_code == 201
    created = len(gateway.created)
    replay = _post(ee, parent, token, deployment="dep-2")
    assert replay.status_code == 401, replay.content
    assert len(gateway.created) == created


def test_a_forged_assertion_is_401(world, gateway, grant_signer):
    org, owner, workspace, ee, parent = world
    token = person_assertion(grant_signer, owner, org, workspace)
    head, body, signature = token.rsplit(".", 2)[0], *token.rsplit(".", 2)[1:]
    forged = f"{head}.{body}.{signature[:-4]}AAAA"
    assert _post(ee, parent, forged).status_code == 401
    assert _grant_model().objects.count() == 0


def test_the_owner_must_be_the_assertions_person_not_a_fallback(
    world, gateway, grant_signer
):
    """The parent's live owner or its live adopter: another Owner or Admin who is
    neither is 409 parent_key_unowned, and nothing is made."""
    org, owner, workspace, ee, parent = world
    stranger = _admin(org)
    token = person_assertion(grant_signer, stranger, org, workspace, role="admin")
    created = len(gateway.created)
    response = _post(ee, parent, token)
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "parent_key_unowned"
    assert len(gateway.created) == created
    # The parent's live adopter may.
    AgentccEEAgentKey.objects.filter(api_key=parent).update(adopted_by=stranger)
    again = person_assertion(grant_signer, stranger, org, workspace, role="admin")
    made = _post(ee, parent, again)
    assert made.status_code == 201, made.content
    grant = _grant_model().objects.get(pk=made.json()["result"]["grant_id"])
    assert grant.api_key.user_id == stranger.id


def test_the_audit_names_the_person_and_the_grant_never_the_key(
    world, gateway, grant_signer
):
    org, owner, workspace, ee, parent = world
    token = person_assertion(grant_signer, owner, org, workspace)
    made = _post(ee, parent, token, deployment="dep-audit").json()["result"]
    entry = AuditLog.objects.filter(
        organization=org, target_id=made["grant_id"]
    ).latest("created_at")
    assert entry.actor_id == owner.id
    assert entry.metadata["deployment"] == "dep-audit"
    assert made["key"] not in repr(entry.metadata)


def test_the_agent_key_mint_stays_off_whatever_the_grant_mint_does(world, gateway):
    org, owner, workspace, ee, parent = world
    response = ee.post(
        "/agentcc/mcp/service/agent-keys/",
        {"workspace": str(workspace.id)},
        format="json",
        HTTP_IDEMPOTENCY_KEY="00000000-0000-7000-8000-000000000000",
    )
    assert response.status_code == 409
    assert response.json()["code"] == "feature_unavailable_733"


def test_a_revoke_whose_gateway_sync_failed_is_not_reported_revoked(
    world, gateway, grant_signer
):
    org, owner, workspace, ee, parent = world
    made = _post(
        ee, parent, person_assertion(grant_signer, owner, org, workspace)
    ).json()["result"]
    gateway.revoke_status = 500
    response = ee.delete(
        _url(parent, made["grant_id"]), {"reason": "grant_rejected"}, format="json"
    )
    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "gateway_sync_failed"
    assert not (isinstance(body.get("result"), dict) and body["result"].get("revoked"))

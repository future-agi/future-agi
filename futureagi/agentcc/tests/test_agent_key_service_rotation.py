"""EE's service credential rotates a person-owned agent key, keeping its owner.

POST mcp/service/agent-keys/<id>/rotate/ (fi-security ruling, conditions 1-9).
Each condition has named tests below; every key, secret and assertion is
generated at run time.
"""

from datetime import timedelta

import pytest
from django.urls import include, path
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccAPIKey, AgentccUsedAssertion
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services import ee_agent_key_policy
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.tests import grant_mint_support as _grant_mint_support
from agentcc.tests import (
    test_deployment_grant_person_mint as _test_deployment_grant_person_mint,
)
from agentcc.tests.grant_mint_support import (  # noqa: F401  (fixtures and helpers)
    ASSERTION_HEADER,
    person_assertion,
)
from agentcc.tests.test_deployment_grant_person_mint import (  # noqa: F401
    _admin,
    _ee,
)
from agentcc.tests.test_deployment_grants import _org
from agentcc.tests.test_mcp_service_provisioning import KEYS, uuid7

# Shared fixtures, bound by name so pytest finds them in this module.
grant_signer = _grant_mint_support.grant_signer
gateway = _test_deployment_grant_person_mint.gateway

MINT = "agentcc.agent_keys.mint"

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
def _env(settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True


@pytest.fixture
def world(gateway, grant_signer):
    """An org, its Owner, a workspace, EE's client, and a person-minted key
    that is old enough to rotate: (org, owner, workspace, ee, key_id, raw)."""
    org, owner, workspace = _org("Rotate Org")
    ee, credential = _ee(org, owner)
    token = person_assertion(grant_signer, owner, org, workspace, purpose=MINT)
    response = ee.post(
        KEYS,
        {"workspace": str(workspace.id)},
        format="json",
        HTTP_IDEMPOTENCY_KEY=uuid7(),
        **{ASSERTION_HEADER: token},
    )
    assert response.status_code == 201, response.content
    result = response.json()["result"]
    _age(result["agent_key_id"], hours=24)
    return org, owner, workspace, ee, result["agent_key_id"], result["key"]


def _binding(key_id):
    return AgentccEEAgentKey.objects.get(api_key__gateway_key_id=key_id)


def _age(key_id, hours=0, days=0):
    """Make the binding older: its creation and its consent."""
    delta = timedelta(hours=hours, days=days)
    binding = _binding(key_id)
    AgentccEEAgentKey.objects.filter(pk=binding.pk).update(
        created_at=binding.created_at - delta,
        consent_at=binding.consent_at - delta,
    )


def _rotate(ee, workspace, key_id, **extra):
    return ee.post(
        f"{KEYS}{key_id}/rotate/",
        {"workspace": str(workspace.id)},
        format="json",
        **extra,
    )


def _fresh(grant_signer, person, org, workspace, **kw):
    return {
        ASSERTION_HEADER: person_assertion(
            grant_signer, person, org, workspace, purpose=MINT, **kw
        )
    }


def _live_keys(org):
    return list(ee_agent_key_policy.live_agent_keys(org))


# --- 1. Rotate only: it never creates ------------------------------------------


def test_c1_rotation_of_an_unknown_key_is_404_and_creates_nothing(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    created = len(gateway.created)
    response = _rotate(ee, workspace, "key_" + "0" * 24)
    assert response.status_code == 404, response.content
    assert _rotate(ee, workspace, "not-a-key").status_code == 404
    assert len(gateway.created) == created


def test_c1_a_revoked_key_is_not_rotated_back_to_life(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    assert ee.post(f"{KEYS}{key_id}/revoke/", {}, format="json").status_code == 200
    created = len(gateway.created)
    response = _rotate(ee, workspace, key_id)
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "agent_key_not_rotatable"
    assert len(gateway.created) == created


def test_c1_a_key_nobody_minted_for_a_person_is_not_rotated(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    AgentccEEAgentKey.objects.filter(api_key__gateway_key_id=key_id).update(
        consent_at=None
    )
    created = len(gateway.created)
    response = _rotate(ee, workspace, key_id)
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "agent_key_not_rotatable"
    assert len(gateway.created) == created


def test_c1_rotation_does_not_open_the_ownerless_mint(world, gateway):
    """Ownership is immutable, so an ownerless key cannot be staged; the
    refusal for one is the same consent_at/owner check as above. What this
    pins: the ownerless mint is still off and a service-only mint still
    makes nothing."""
    org, owner, workspace, ee, key_id, raw = world
    assert provisioning.agent_key_minting_enabled() is False
    created = len(gateway.created)
    response = ee.post(
        KEYS,
        {"workspace": str(workspace.id)},
        format="json",
        HTTP_IDEMPOTENCY_KEY=uuid7(),
    )
    assert response.status_code == 409
    assert len(gateway.created) == created


# --- 2. Possession: this install's key, in this workspace ------------------------


def test_c2_another_installs_credential_cannot_rotate_the_key(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    other_org, other_owner, other_workspace = _org("Other Rotate Org")
    other_ee, _ = _ee(other_org, other_owner)
    created = len(gateway.created)
    for named in (workspace, other_workspace):
        response = _rotate(other_ee, named, key_id)
        assert response.status_code == 404, response.content
    assert len(gateway.created) == created
    assert not AgentccEEAgentKey.objects.filter(rotated_from__isnull=False).exists()


def test_c2_another_workspace_of_the_same_org_is_refused(world, gateway):
    from accounts.models.workspace import Workspace

    org, owner, workspace, ee, key_id, raw = world
    sibling = Workspace.no_workspace_objects.create(
        name="Sibling", organization=org, is_active=True, created_by=owner
    )
    created = len(gateway.created)
    response = _rotate(ee, sibling, key_id)
    assert response.status_code == 404, response.content
    assert len(gateway.created) == created


def test_c2_no_credential_or_a_person_session_cannot_rotate(world, gateway):
    from rest_framework.test import APIClient

    org, owner, workspace, ee, key_id, raw = world
    anonymous = APIClient().post(
        f"{KEYS}{key_id}/rotate/",
        {"workspace": str(workspace.id)},
        format="json",
    )
    assert anonymous.status_code in (401, 403)
    session = APIClient()
    session.force_authenticate(owner)
    assert session.post(
        f"{KEYS}{key_id}/rotate/",
        {"workspace": str(workspace.id)},
        format="json",
    ).status_code in (401, 403)


def test_c2_the_route_is_on_the_service_allowlist():
    from agentcc.views import mcp_service_provisioning as views

    assert "agentcc-mcp-service-agent-key-rotate" in views.SERVICE_ROUTE_ALLOWLIST


# --- 3. The owner is re-checked live ---------------------------------------------


def test_c3_a_demoted_owner_is_409_and_the_key_parks(world, gateway):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org, owner, workspace, ee, key_id, raw = world
    OrganizationMembership.no_workspace_objects.filter(
        user=owner, organization=org
    ).update(level=Level.VIEWER, role=OrganizationRoles.MEMBER)
    created = len(gateway.created)
    response = _rotate(ee, workspace, key_id)
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "owner_not_authorised"
    assert len(gateway.created) == created
    binding = _binding(key_id)
    assert binding.parked_at is not None
    assert binding.parked_reason == provisioning.PARK_OWNER
    # No fallback owner: a promoted bystander changes nothing, a parked key
    # stays parked until its owner re-enables it.
    _admin(org)
    again = _rotate(ee, workspace, key_id)
    assert again.status_code == 409
    assert len(gateway.created) == created
    assert not AgentccEEAgentKey.objects.filter(rotated_from__isnull=False).exists()


def test_c3_a_departed_owner_is_409_and_the_key_parks(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    OrganizationMembership.no_workspace_objects.filter(
        user=owner, organization=org
    ).update(is_active=False)
    created = len(gateway.created)
    response = _rotate(ee, workspace, key_id)
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "owner_not_authorised"
    assert len(gateway.created) == created
    assert _binding(key_id).parked_reason == provisioning.PARK_OWNER


def test_c3_a_deactivated_owner_is_409(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    type(owner).objects.filter(pk=owner.pk).update(is_active=False)
    assert _rotate(ee, workspace, key_id).status_code == 409
    assert _binding(key_id).parked_at is not None


# --- 4. Same org, workspace, scope; no widening ---------------------------------


def test_c4_the_new_key_keeps_owner_org_workspace_and_scope(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    response = _rotate(ee, workspace, key_id)
    assert response.status_code == 201, response.content
    result = response.json()["result"]
    assert result["agent_key_id"] != key_id
    assert result["previous_agent_key_id"] == key_id
    assert result["key"].startswith("sk-agentcc-")
    new = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=result["agent_key_id"])
    old = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id)
    assert new.user_id == old.user_id == owner.id
    assert new.organization_id == old.organization_id == org.id
    binding = AgentccEEAgentKey.objects.get(api_key=new)
    assert binding.workspace_id == workspace.id
    assert binding.rotated_from_id == _binding(key_id).id
    metadata = gateway.metadata
    assert metadata[result["agent_key_id"]] == metadata[key_id]
    assert metadata[result["agent_key_id"]]["scopes"] == ee_agent_key_policy.SCOPES


def test_c4_the_request_cannot_widen_scope_or_name_an_owner(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    created = len(gateway.created)
    for extra in (
        {"scopes": "mcp,models,admin"},
        {"user": str(owner.id)},
        {"organization": str(org.id)},
        {"budget_usd": "1000000"},
    ):
        response = ee.post(
            f"{KEYS}{key_id}/rotate/",
            {"workspace": str(workspace.id), **extra},
            format="json",
        )
        assert response.status_code == 400, (extra, response.content)
    assert len(gateway.created) == created


def test_c4_the_new_key_never_outlives_the_consent_horizon(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    _age(key_id, days=80)  # 10 days of consent left
    binding = _binding(key_id)
    result = _rotate(ee, workspace, key_id).json()["result"]
    new = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=result["agent_key_id"])
    assert new.expires_at <= binding.consent_at + provisioning.CONSENT_HORIZON


# --- 5. Consent horizon --------------------------------------------------------


def test_c5_a_rotation_carries_consent_over_and_never_refreshes_it(world):
    org, owner, workspace, ee, key_id, raw = world
    before = _binding(key_id).consent_at
    result = _rotate(ee, workspace, key_id).json()["result"]
    assert _binding(result["agent_key_id"]).consent_at == before


def test_c5_past_ninety_days_the_key_parks_with_a_fixed_reason(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    _age(key_id, days=91)
    created = len(gateway.created)
    response = _rotate(ee, workspace, key_id)
    assert response.status_code == 409, response.content
    body = response.json()
    assert body["code"] == "consent_horizon_elapsed"
    assert body["reason"] == provisioning.PARK_HORIZON
    assert len(gateway.created) == created
    binding = _binding(key_id)
    assert (binding.parked_at is not None, binding.parked_reason) == (
        True,
        provisioning.PARK_HORIZON,
    )
    assert AuditLog.objects.filter(
        organization=org, action=provisioning.AUDIT_AGENT_KEY_ROTATION_PARKED
    ).exists()
    # A repeat stays refused without a fresh assertion.
    assert _rotate(ee, workspace, key_id).status_code == 409


def test_c5_a_fresh_assertion_of_the_owner_re_enables_and_rotates(
    world, gateway, grant_signer
):
    org, owner, workspace, ee, key_id, raw = world
    _age(key_id, days=91)
    assert _rotate(ee, workspace, key_id).status_code == 409
    response = _rotate(
        ee, workspace, key_id, **_fresh(grant_signer, owner, org, workspace)
    )
    assert response.status_code == 201, response.content
    new = _binding(response.json()["result"]["agent_key_id"])
    assert new.consent_at > timezone.now() - timedelta(minutes=5)
    old = _binding(key_id)
    assert old.parked_at is None
    assert AgentccUsedAssertion.objects.count() >= 1
    assert AuditLog.objects.filter(
        organization=org, action=provisioning.AUDIT_AGENT_KEY_ROTATION_REENABLED
    ).exists()


def test_c5_an_assertion_of_another_person_does_not_re_enable(
    world, gateway, grant_signer
):
    org, owner, workspace, ee, key_id, raw = world
    _age(key_id, days=91)
    other = _admin(org)
    spent = AgentccUsedAssertion.objects.count()
    created = len(gateway.created)
    response = _rotate(
        ee,
        workspace,
        key_id,
        **_fresh(grant_signer, other, org, workspace, role="admin"),
    )
    assert response.status_code == 403, response.content
    assert len(gateway.created) == created
    assert AgentccUsedAssertion.objects.count() == spent


def test_c5_an_assertion_that_names_an_api_key_does_not_re_enable(
    world, gateway, grant_signer
):
    org, owner, workspace, ee, key_id, raw = world
    _age(key_id, days=91)
    spent = AgentccUsedAssertion.objects.count()
    response = _rotate(
        ee,
        workspace,
        key_id,
        **_fresh(grant_signer, owner, org, workspace, auth_method="api_key"),
    )
    assert response.status_code == 403, response.content
    assert AgentccUsedAssertion.objects.count() == spent


# --- 6. The old key is revoked after the overlap -----------------------------------


def test_c6_the_overlap_is_shorter_than_the_sweep_interval():
    assert provisioning.ROTATION_OVERLAP < provisioning.ROTATION_SWEEP_INTERVAL


def test_c6_the_old_key_works_during_the_overlap_and_is_revoked_after_it(
    world, gateway
):
    org, owner, workspace, ee, key_id, raw = world
    result = _rotate(ee, workspace, key_id).json()["result"]
    new_id = result["agent_key_id"]
    old = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id)
    assert old.status == AgentccAPIKey.ACTIVE
    assert len(_live_keys(org)) == 2
    soon = timezone.now() + provisioning.ROTATION_OVERLAP - timedelta(minutes=1)
    assert provisioning.revoke_rotated_keys(now=soon) == 0
    assert key_id not in gateway.revoked
    later = timezone.now() + provisioning.ROTATION_OVERLAP + timedelta(minutes=1)
    assert provisioning.revoke_rotated_keys(now=later) == 1
    old.refresh_from_db()
    assert old.status == AgentccAPIKey.REVOKED
    assert key_id in gateway.revoked
    assert [k.gateway_key_id for k in _live_keys(org)] == [new_id]


def test_c6_a_failed_revoke_retries_and_alerts(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    _rotate(ee, workspace, key_id)
    later = timezone.now() + provisioning.ROTATION_OVERLAP + timedelta(minutes=1)
    gateway.revoke_status = 500
    with capture_logs() as logs:
        assert provisioning.revoke_rotated_keys(now=later) == 0
    assert any(
        entry["event"] == "ee_agent_key_rotation_revoke_failed"
        and entry["log_level"] == "error"
        for entry in logs
    )
    binding = _binding(key_id)
    assert binding.rotation_revoke_pending is True
    assert binding.rotation_revoke_attempts == 1
    assert AuditLog.objects.filter(
        organization=org, action=provisioning.AUDIT_ROTATED_KEY_REVOKE_FAILED
    ).exists()
    # Retried on the next sweep, and done once the gateway takes it.
    gateway.revoke_status = None
    assert provisioning.revoke_rotated_keys(now=later) == 1
    binding = _binding(key_id)
    assert binding.rotation_revoke_pending is False
    assert (
        AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id).status
        == AgentccAPIKey.REVOKED
    )
    # Nothing is left to do.
    assert provisioning.revoke_rotated_keys(now=later) == 0


def test_c6_the_sweep_task_revokes_a_lapsed_key(world, gateway):
    from agentcc.tasks import revoke_rotated_ee_agent_keys

    org, owner, workspace, ee, key_id, raw = world
    _rotate(ee, workspace, key_id)
    AgentccEEAgentKey.objects.filter(api_key__gateway_key_id=key_id).update(
        rotation_overlap_until=timezone.now() - timedelta(seconds=1)
    )
    assert revoke_rotated_ee_agent_keys() == 1
    assert key_id in gateway.revoked


def test_c6_the_sweep_is_scheduled():
    from tfc.celery import celery_app as app

    assert any(
        entry["task"] == "agentcc.revoke_rotated_ee_agent_keys"
        for entry in app.conf.beat_schedule.values()
    )


# --- 7. At most one rotation per key per sweep interval ------------------------------


def test_c7_a_second_rotation_of_the_same_key_is_429(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    assert _rotate(ee, workspace, key_id).status_code == 201
    created = len(gateway.created)
    again = _rotate(ee, workspace, key_id)
    assert again.status_code == 429, again.content
    assert again.json()["code"] == "rotation_too_soon"
    assert len(gateway.created) == created


def test_c7_a_key_made_by_a_rotation_waits_out_the_interval_too(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    new_id = _rotate(ee, workspace, key_id).json()["result"]["agent_key_id"]
    created = len(gateway.created)
    assert _rotate(ee, workspace, new_id).status_code == 429
    assert len(gateway.created) == created
    _age(new_id, hours=24)
    assert _rotate(ee, workspace, new_id).status_code == 201


def test_c7_the_interval_is_the_binding_not_a_header(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    assert _rotate(ee, workspace, key_id).status_code == 201
    forged = _rotate(ee, workspace, key_id, HTTP_IDEMPOTENCY_KEY=uuid7())
    assert forged.status_code == 429


# --- 8. Audit and secrecy ------------------------------------------------------------


def test_c8_the_audit_names_the_service_credential_on_behalf_of_the_owner(world):
    org, owner, workspace, ee, key_id, raw = world
    result = _rotate(ee, workspace, key_id).json()["result"]
    entry = AuditLog.objects.filter(
        organization=org, action=provisioning.AUDIT_AGENT_KEY_ROTATED
    ).latest("created_at")
    assert entry.actor_id is None
    assert entry.metadata["actor"] == provisioning.EE_OWNER
    assert entry.metadata["service_credential"].startswith(
        provisioning.SERVICE_API_KEY_PREFIX
    )
    assert entry.metadata["on_behalf_of"] == str(owner.pk)
    assert entry.metadata["agent_key_id"] == result["agent_key_id"]
    assert entry.metadata["previous_agent_key_id"] == key_id
    assert entry.metadata["workspace"] == str(workspace.id)


def test_c8_the_new_value_is_in_the_answer_once_and_nowhere_else(world, gateway):
    org, owner, workspace, ee, key_id, raw = world
    with capture_logs() as logs:
        response = _rotate(ee, workspace, key_id)
        _rotate(ee, workspace, key_id)  # a refused repeat
        listing = ee.get(f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-keys/")
    assert response.status_code == 201
    assert response["Cache-Control"] == "no-store"
    new_raw = response.json()["result"]["key"]
    assert listing.status_code == 200
    assert new_raw not in listing.content.decode()
    assert raw not in listing.content.decode()
    assert new_raw not in repr(logs) and raw not in repr(logs)
    for row in AuditLog.objects.filter(organization=org):
        assert new_raw not in repr(row.metadata) + str(row.target_id)
    assert new_raw not in repr(list(AgentccAPIKey.no_workspace_objects.values()))
    assert new_raw not in repr(list(AgentccEEAgentKey.objects.values()))


def test_c8_a_refused_rotation_returns_no_key(world):
    org, owner, workspace, ee, key_id, raw = world
    _age(key_id, days=91)
    body = _rotate(ee, workspace, key_id).content.decode()
    assert "sk-agentcc-" not in body


# --- 9. The kill switch ----------------------------------------------------------------


def test_c9_rotation_is_on_by_default():
    assert provisioning.agent_key_rotation_enabled() is True


def test_c9_the_switch_stops_rotation_but_not_list_or_revoke(world, gateway, settings):
    org, owner, workspace, ee, key_id, raw = world
    settings.AGENT_KEY_ROTATION_ENABLED = False
    created = len(gateway.created)
    response = _rotate(ee, workspace, key_id)
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "agent_key_rotation_disabled"
    assert len(gateway.created) == created
    listing = ee.get(f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-keys/")
    assert listing.status_code == 200
    assert ee.post(f"{KEYS}{key_id}/revoke/", {}, format="json").status_code == 200


def test_c9_the_switch_does_not_leave_two_live_keys(world, gateway, settings):
    org, owner, workspace, ee, key_id, raw = world
    _rotate(ee, workspace, key_id)
    settings.AGENT_KEY_ROTATION_ENABLED = False
    later = timezone.now() + provisioning.ROTATION_OVERLAP + timedelta(minutes=1)
    assert provisioning.revoke_rotated_keys(now=later) == 1
    assert key_id in gateway.revoked


def test_c9_a_value_that_is_not_true_is_off(settings):
    settings.AGENT_KEY_ROTATION_ENABLED = "yes"
    assert provisioning.agent_key_rotation_enabled() is False

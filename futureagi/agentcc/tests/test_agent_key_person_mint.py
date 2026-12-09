"""The agent-key mint turns ON only behind a person.

POST mcp/service/agent-keys/ needs EE's service credential AND the host assertion
(``X-Host-Assertion``, purpose ``agentcc.agent_keys.mint``) of the live, signed-in Owner or
Admin who starts it, for this org and this workspace. The key is owned by that person. A
service-only call stays refused (ownerless keys stay OFF), an assertion that names an API key
is refused, and the assertion's jti is spent only by a mint that succeeds.

Every key, secret and assertion is generated at run time.
"""

import pytest
from django.urls import include, path
from structlog.testing import capture_logs

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccAPIKey, AgentccUsedAssertion
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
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
def world(gateway):
    org, owner, workspace = _org("Mint Org")
    ee, credential = _ee(org, owner)
    return org, owner, workspace, ee


def _mint(ee, workspace, assertion=None, idem=None):
    extra = {ASSERTION_HEADER: assertion} if assertion else {}
    return ee.post(
        KEYS,
        {"workspace": str(workspace.id)},
        format="json",
        HTTP_IDEMPOTENCY_KEY=idem or uuid7(),
        **extra,
    )


def _assert(signer, person, org, workspace, **kw):
    kw.setdefault("purpose", MINT)
    return person_assertion(signer, person, org, workspace, **kw)


def test_the_service_credential_alone_is_still_refused_and_makes_nothing(
    world, gateway
):
    org, owner, workspace, ee = world
    response = _mint(ee, workspace)
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "feature_unavailable_733"
    assert gateway.created == []
    assert not AgentccEEAgentKey.objects.exists()


def test_a_valid_person_assertion_mints_201_with_the_key_once_owned_by_the_person(
    world, gateway, grant_signer
):
    org, owner, workspace, ee = world
    token = _assert(grant_signer, owner, org, workspace)
    response = _mint(ee, workspace, token)
    assert response.status_code == 201, response.content
    result = response.json()["result"]
    assert result["key"].startswith("sk-agentcc-")
    key = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=result["agent_key_id"])
    assert key.user_id == owner.id
    assert AgentccEEAgentKey.objects.get(api_key=key).workspace_id == workspace.id
    assert AgentccUsedAssertion.objects.count() == 1
    # Digest only at rest: the raw value is on no stored column.
    assert result["key"] not in repr(key.__dict__)


def test_an_assertion_for_another_org_is_refused_and_makes_nothing(
    world, gateway, grant_signer
):
    org, owner, workspace, ee = world
    other_org, other_owner, other_workspace = _org("Other Mint Org")
    token = _assert(grant_signer, other_owner, other_org, other_workspace)
    response = _mint(ee, workspace, token)
    assert response.status_code == 401, response.content
    assert gateway.created == []
    assert AgentccUsedAssertion.objects.count() == 0


def test_an_assertion_for_another_workspace_is_refused_and_does_not_spend_the_jti(
    world, gateway, grant_signer
):
    from accounts.models.workspace import Workspace

    org, owner, workspace, ee = world
    sibling = Workspace.no_workspace_objects.create(
        name="Sibling", organization=org, is_active=True, created_by=owner
    )
    token = _assert(grant_signer, owner, org, sibling)
    response = _mint(ee, workspace, token)
    assert response.status_code == 401, response.content
    assert gateway.created == []
    assert AgentccUsedAssertion.objects.count() == 0


def test_the_wrong_purpose_is_403_and_the_jti_is_not_spent(
    world, gateway, grant_signer
):
    org, owner, workspace, ee = world
    wrong = _assert(
        grant_signer, owner, org, workspace, purpose="agentcc.deployment_grants.mint"
    )
    refused = _mint(ee, workspace, wrong)
    assert refused.status_code == 403, refused.content
    assert refused.json()["code"] == "assertion_purpose_mismatch"
    assert AgentccUsedAssertion.objects.count() == 0
    assert gateway.created == []
    # The same assertion, spent at the verb it was issued for, is still fresh.
    ok = ee.put(
        f"/agentcc/managed-tools/settings/?workspace={workspace.pk}",
        {"enabled": False},
        format="json",
        **{
            ASSERTION_HEADER: _assert(
                grant_signer,
                owner,
                org,
                workspace,
                purpose="agentcc.managed_tools.write",
            )
        },
    )
    assert ok.status_code == 200, ok.content


def test_a_mint_that_is_refused_does_not_spend_the_jti(world, gateway, grant_signer):
    org, owner, workspace, ee = world
    token = _assert(grant_signer, owner, org, workspace)
    gateway.down = True
    refused = _mint(ee, workspace, token)
    assert refused.status_code == 503, refused.content
    assert AgentccUsedAssertion.objects.count() == 0
    gateway.down = False
    assert _mint(ee, workspace, token).status_code == 201


def test_an_inactive_person_is_403(world, gateway, grant_signer):
    org, owner, workspace, ee = world
    gone = _admin(org)
    token = _assert(grant_signer, gone, org, workspace, role="admin")
    OrganizationMembership.no_workspace_objects.filter(user=gone).update(
        is_active=False
    )
    response = _mint(ee, workspace, token)
    assert response.status_code == 403, response.content
    assert gateway.created == []
    assert AgentccUsedAssertion.objects.count() == 0


def test_a_person_without_owner_or_admin_rights_is_403(world, gateway, grant_signer):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org, owner, workspace, ee = world
    member = _admin(org, level=Level.VIEWER, role=OrganizationRoles.MEMBER)
    token = _assert(grant_signer, member, org, workspace, role="member")
    response = _mint(ee, workspace, token)
    assert response.status_code == 403, response.content
    assert gateway.created == []


def test_a_replayed_assertion_is_401(world, gateway, grant_signer):
    org, owner, workspace, ee = world
    token = _assert(grant_signer, owner, org, workspace)
    assert _mint(ee, workspace, token).status_code == 201
    created = len(gateway.created)
    replay = _mint(ee, workspace, token)
    assert replay.status_code == 401, replay.content
    assert len(gateway.created) == created


def test_a_forged_assertion_is_401(world, gateway, grant_signer):
    org, owner, workspace, ee = world
    token = _assert(grant_signer, owner, org, workspace)
    head, body, signature = token.rsplit(".", 2)
    forged = f"{head}.{body}.{signature[:-4]}AAAA"
    assert _mint(ee, workspace, forged).status_code == 401
    assert gateway.created == []


def test_an_assertion_that_names_an_api_key_is_403_and_makes_nothing(
    world, gateway, grant_signer
):
    org, owner, workspace, ee = world
    token = _assert(grant_signer, owner, org, workspace, auth_method="api_key")
    response = _mint(ee, workspace, token)
    assert response.status_code == 403, response.content
    assert gateway.created == []
    assert AgentccUsedAssertion.objects.count() == 0


def test_the_exchange_refuses_the_mint_purpose_to_an_api_key():
    from accounts.omega_session import PURPOSES

    assert MINT in PURPOSES
    from accounts.omega_session import HUMAN_ONLY_PURPOSES

    assert MINT in HUMAN_ONLY_PURPOSES


def test_the_audit_names_the_key_workspace_and_person_never_the_key(
    world, gateway, grant_signer
):
    org, owner, workspace, ee = world
    token = _assert(grant_signer, owner, org, workspace)
    result = _mint(ee, workspace, token).json()["result"]
    entry = AuditLog.objects.filter(
        organization=org, action=provisioning.AUDIT_AGENT_KEY_MINTED
    ).latest("created_at")
    assert entry.actor_id == owner.id
    assert entry.metadata["agent_key_id"] == result["agent_key_id"]
    assert entry.metadata["workspace"] == str(workspace.id)
    assert result["key"] not in repr(entry.metadata)


def test_the_key_is_in_no_log_audit_row_or_error(world, gateway, grant_signer):
    org, owner, workspace, ee = world
    with capture_logs() as logs:
        token = _assert(grant_signer, owner, org, workspace)
        result = _mint(ee, workspace, token).json()["result"]
        _mint(ee, workspace, token)  # a replay is an error answer
    raw = result["key"]
    assert raw not in repr(logs)
    for row in AuditLog.objects.filter(organization=org):
        assert raw not in repr(row.metadata) + str(row.target_id)
    assert raw not in repr(list(AgentccAPIKey.no_workspace_objects.values()))


def test_the_ownerless_switch_stays_off(world, gateway):
    assert provisioning.agent_key_minting_enabled() is False


def test_the_person_mint_off_switch_refuses_and_spends_no_jti(
    world, gateway, grant_signer, settings
):
    org, owner, workspace, ee = world
    token = _assert(grant_signer, owner, org, workspace)
    idem = uuid7()
    settings.EE_AGENT_KEY_PERSON_MINT_ENABLED = False
    refused = _mint(ee, workspace, token, idem)
    assert refused.status_code == 409, refused.content
    assert refused.json()["code"] == "feature_unavailable_733"
    assert gateway.created == []
    assert not AgentccEEAgentKey.objects.exists()
    assert AgentccUsedAssertion.objects.count() == 0
    # The jti is still fresh: the same assertion mints once the switch is on.
    settings.EE_AGENT_KEY_PERSON_MINT_ENABLED = True
    assert _mint(ee, workspace, token, idem).status_code == 201


def test_the_person_mint_off_switch_leaves_revoke_and_usage_available(
    world, gateway, grant_signer, settings
):
    org, owner, workspace, ee = world
    made = _mint(ee, workspace, _assert(grant_signer, owner, org, workspace))
    assert made.status_code == 201, made.content
    key_id = made.json()["result"]["agent_key_id"]
    settings.EE_AGENT_KEY_PERSON_MINT_ENABLED = False
    usage = ee.get(f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-keys/")
    assert usage.status_code == 200, usage.content
    revoked = ee.post(f"{KEYS}{key_id}/revoke/")
    assert revoked.status_code == 200, revoked.content


def test_the_person_mint_is_on_when_the_off_switch_is_absent(
    world, gateway, grant_signer, settings
):
    org, owner, workspace, ee = world
    if hasattr(settings, "EE_AGENT_KEY_PERSON_MINT_ENABLED"):
        del settings.EE_AGENT_KEY_PERSON_MINT_ENABLED
    token = _assert(grant_signer, owner, org, workspace)
    assert _mint(ee, workspace, token).status_code == 201


@pytest.mark.parametrize("value", [None, 0, "", "true", "True", "false", 1, [], {}])
def test_a_non_boolean_person_mint_switch_value_fails_closed(
    world, gateway, grant_signer, settings, value
):
    org, owner, workspace, ee = world
    settings.EE_AGENT_KEY_PERSON_MINT_ENABLED = value
    token = _assert(grant_signer, owner, org, workspace)
    assert _mint(ee, workspace, token).status_code == 409
    assert gateway.created == []
    assert AgentccUsedAssertion.objects.count() == 0

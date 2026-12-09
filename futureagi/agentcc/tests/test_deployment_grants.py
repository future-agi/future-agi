"""FA-1: per-deployment gateway grants, minted only from EE's deployment start.

Omega EE exchanges a live agent key of a workspace (the parent) for a grant:
a gateway key of its own with reserved metadata ``scopes=models``, spend capped
at the workspace's cap, a lifetime of 7 days at most and the deployment it is
for. Only EE's per-org service credential authenticates; the mint is
idempotent on the Idempotency-Key header over the full input identity.

The gateway is faked at its admin client; every key and secret is generated at
run time.
"""

import hashlib
import secrets
from datetime import timedelta

import pytest
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from agentcc.models import AgentccAPIKey
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.models.mcp_service_provisioning import AgentccEEServiceCredential
from agentcc.services import auth_bridge, ee_credential_retirement
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.services import ee_agent_key_policy as policy
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.grant_mint_support import (
    ASSERTION_HEADER,
    attesting,
    install_signer,
    person_assertion,
    the_signer,
)
from agentcc.tests.test_mcp_service_provisioning import (
    FakeGateway,
    _bearer,
    _client,
    _org,
    _workspace,
)

urlpatterns = [
    path("agentcc/", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("tfc.urls")),
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]

GATEWAY_TARGETS = (
    "agentcc.services.auth_bridge.get_gateway_client",
    "agentcc.services.config_push.get_gateway_client",
    "agentcc.services.mcp_service_provisioning.get_gateway_client",
    "agentcc.services.deployment_grants.get_gateway_client",
    "agentcc.services.ee_credential_retirement.get_gateway_client",
)
ANSWER_FIELDS = {
    "key",
    "grant_id",
    "agent_key_id",
    "organization",
    "workspace",
    "deployment",
    "revision",
    "gateway_scopes",
    "spend_cap_micros",
    "issued_at",
    "expires_at",
}


class MetadataGateway(FakeGateway):
    """The fake gateway, remembering the metadata each key was created with."""

    def __init__(self):
        super().__init__()
        self.metadata = {}

    def create_key(self, name, owner="", models=None, providers=None, metadata=None):
        made = super().create_key(name, owner, models, providers, metadata)
        self.metadata[made["id"]] = dict(metadata or {})
        return made

    def revoke_key_confirmed(self, key_id):
        self.revoked.append(key_id)
        return True

    def list_keys(self):
        return {"data": list(getattr(self, "listing", []))}

    def import_keys(self, payload):
        return {"loaded": 0}

    def get_key(self, key_id):
        if key_id in self.revoked:
            return {
                "id": key_id,
                "status": "revoked",
                "metadata": {
                    "org_id": str(
                        AgentccAPIKey.no_workspace_objects.get(
                            gateway_key_id=key_id
                        ).organization_id
                    )
                },
            }
        raise GatewayClientError("not found", status_code=404)


@pytest.fixture
def gateway(monkeypatch):
    fake = MetadataGateway()
    for target in GATEWAY_TARGETS:
        monkeypatch.setattr(target, lambda: fake, raising=False)
    return fake


@pytest.fixture(autouse=True)
def _env(monkeypatch, settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    install_signer(monkeypatch)
    # The ensure and agent-key routes these tests also use (rotation, quotas) are
    # behind the ownerless-key switch; the grant mint is not.
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: True)
    monkeypatch.delenv(policy.CAP_ENV, raising=False)
    monkeypatch.delenv(policy.DEFAULT_BUDGET_ENV, raising=False)


def _ee(org, owner):
    """EE's client with a service credential, written directly: issuing one
    through the API is off in this release (KI-733-EE-RELAY)."""
    secret = secrets.token_urlsafe(32)
    credential = AgentccEEServiceCredential.objects.create(
        organization=org,
        api_key=provisioning.SERVICE_API_KEY_PREFIX + secrets.token_hex(16),
        secret_hash=provisioning._secret_hash(secret),
        created_by=owner,
    )
    return attesting(_client(credential.api_key, secret), org, owner), credential


def _grant_model():
    from agentcc.models import AgentccDeploymentGrant

    return AgentccDeploymentGrant


def _parent(org, workspace, owner, *, status=AgentccAPIKey.ACTIVE, expires_in=90):
    """A live EE agent key of the workspace, as the provisioning mint binds it
    (written directly: the mint itself is off in this release)."""
    raw = "sk-agentcc-" + secrets.token_urlsafe(24)
    key = AgentccAPIKey.no_workspace_objects.create(
        gateway_key_id="key_" + secrets.token_hex(12),
        key_hash=hashlib.sha256(raw.encode()).hexdigest(),
        key_prefix=raw[:14],
        name="Omega EE agent key",
        owner="omega-ee",
        user=owner,
        organization=org,
        status=status,
        expires_at=timezone.now() + timedelta(days=expires_in),
    )
    AgentccEEAgentKey.objects.create(organization=org, workspace=workspace, api_key=key)
    return key


def _url(parent, grant=None):
    base = f"/agentcc/agent-keys/{parent.gateway_key_id}/grants/"
    return base if grant is None else f"{base}{grant}/"


def _idem():
    return "grant-" + secrets.token_hex(8)


def _mint(ee, parent, key=None, as_person=None, **body):
    """A grant mint; the client attests its own person unless ``as_person`` (another
    live Owner or Admin) starts it."""
    body.setdefault("deployment", "dep-1")
    extra = {}
    if as_person is not None:
        extra[ASSERTION_HEADER] = person_assertion(
            the_signer(),
            as_person,
            parent.organization,
            _workspace_of(parent.organization),
        )
    return ee.post(
        _url(parent),
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=key or _idem(),
        **extra,
    )


def _workspace_of(org):
    from accounts.models.workspace import Workspace

    return Workspace.no_workspace_objects.filter(organization=org).first()


@pytest.fixture
def world(gateway):
    org, owner, workspace = _org()
    ee, issued = _ee(org, owner)
    parent = _parent(org, workspace, owner)
    return org, owner, workspace, ee, parent


# --- Mint --------------------------------------------------------------------


def test_mint_makes_a_models_scoped_grant_key(world, gateway):
    org, owner, workspace, ee, parent = world
    response = _mint(ee, parent, deployment="dep-1", revision=3)
    assert response.status_code == 201, response.json()
    assert response["Cache-Control"] == "no-store"
    result = response.json()["result"]
    assert set(result) == ANSWER_FIELDS
    assert result["key"].startswith("sk-agentcc-")
    assert result["deployment"] == "dep-1"
    assert result["gateway_scopes"] == ["models"]

    grant = _grant_model().objects.get(pk=result["grant_id"])
    assert grant.parent_key_id == parent.pk
    assert grant.organization_id == org.id and grant.workspace_id == workspace.id
    assert grant.deployment_id == "dep-1" and grant.revision == 3
    assert grant.revoked_at is None
    assert grant.api_key.gateway_key_id != parent.gateway_key_id
    assert grant.api_key.status == AgentccAPIKey.ACTIVE
    # The key's reserved metadata carries the scope and the grant budget
    # (FA-3: the cap, in dollars, over the grant's whole life).
    sent = gateway.metadata[grant.api_key.gateway_key_id]
    assert sent["scopes"] == "models"
    assert sent["budget_limit_usd"] == "50" and sent["budget_period"] == "grant"
    # No second credential anywhere in the answer.
    assert result["key"] not in {
        str(v) for k, v in result.items() if k != "key"
    }


def test_the_scope_rides_every_key_sync_from_the_grant_row(world):
    org, owner, workspace, ee, parent = world
    grant = _grant_model().objects.get(
        pk=_mint(ee, parent).json()["result"]["grant_id"]
    )
    # A tenant's stored metadata never carries it; the grant row does.
    AgentccAPIKey.no_workspace_objects.filter(pk=grant.api_key.pk).update(
        metadata={"scopes": "mcp,models,admin"}
    )
    key = AgentccAPIKey.no_workspace_objects.get(pk=grant.api_key.pk)
    sent = auth_bridge.server_owned_metadata([key])
    assert sent[key.pk]["scopes"] == "models"
    payload = auth_bridge.gateway_key_payload(key, sent[key.pk])
    assert payload["metadata"]["scopes"] == "models"


def test_the_lifetime_is_clamped_to_seven_days(world):
    org, owner, workspace, ee, parent = world
    before = timezone.now()
    long = _mint(ee, parent, ttl_seconds=90 * 86400).json()["result"]
    short = _mint(ee, parent, ttl_seconds=3600).json()["result"]
    default = _mint(ee, parent).json()["result"]
    grants = _grant_model().objects
    longest = grants.get(pk=long["grant_id"]).expires_at
    assert longest <= timezone.now() + timedelta(days=7)
    assert longest > before + timedelta(days=6, hours=23)
    assert grants.get(pk=default["grant_id"]).expires_at > before + timedelta(days=6)
    shorter = grants.get(pk=short["grant_id"]).expires_at
    assert shorter < before + timedelta(hours=2)
    assert grants.get(pk=long["grant_id"]).api_key.expires_at == longest


# --- The refusals of section 9, FA-1 ------------------------------------------


def test_a_mint_with_no_deployment_is_400_subject_invalid(world, gateway):
    org, owner, workspace, ee, parent = world
    for body in ({}, {"deployment": ""}, {"deployment": "bad deployment!"}, {"deployment": 7}):
        response = ee.post(
            _url(parent), body, format="json", HTTP_IDEMPOTENCY_KEY=_idem()
        )
        assert response.status_code == 400, body
        assert response.json()["code"] == "subject_invalid", body
    assert gateway.created == []
    assert not _grant_model().objects.exists()


def test_the_same_idempotency_key_with_another_input_is_422(world, gateway):
    org, owner, workspace, ee, parent = world
    key = _idem()
    assert _mint(ee, parent, key, deployment="dep-1").status_code == 201
    for other in (
        {"deployment": "dep-2"},
        {"deployment": "dep-1", "spend_cap_micros": 1000},
        {"deployment": "dep-1", "revision": 2},
    ):
        response = _mint(ee, parent, key, **other)
        assert response.status_code == 422, other
        assert response.json()["code"] == "idempotency_key_reused"
        assert "key" not in response.json().get("result", {})
    # Another parent is another input too.
    second = _parent(org, workspace, owner)
    response = _mint(ee, second, key, deployment="dep-1")
    assert response.status_code == 422
    assert response.json()["code"] == "idempotency_key_reused"
    assert len(gateway.created) == 1
    assert _grant_model().objects.count() == 1


def test_a_replay_with_the_same_input_is_409_without_the_secret(world, gateway):
    org, owner, workspace, ee, parent = world
    key = _idem()
    first = _mint(ee, parent, key, deployment="dep-1", spend_cap_micros=500)
    assert first.status_code == 201
    secret = first.json()["result"]["key"]
    replay = _mint(ee, parent, key, deployment="dep-1", spend_cap_micros=500)
    assert replay.status_code == 409
    body = replay.json()
    assert body["code"] == "agent_key_exchange_replayed"
    assert secret not in replay.content.decode()
    assert "sk-agentcc-" not in replay.content.decode()
    assert body["grant_id"] == first.json()["result"]["grant_id"]
    assert len(gateway.created) == 1


def test_a_revoked_parent_or_one_of_another_workspace_is_403(world, gateway):
    org, owner, workspace, ee, parent = world
    # Revoked.
    revoked = _parent(org, workspace, owner, status=AgentccAPIKey.REVOKED)
    response = _mint(ee, revoked)
    assert response.status_code == 403
    assert response.json()["code"] == "parent_key_invalid"
    # Expired.
    expired = _parent(org, workspace, owner, expires_in=-1)
    assert _mint(ee, expired).json()["code"] == "parent_key_invalid"
    # Another workspace: the request names a workspace the parent is not in.
    other = _workspace(org, owner, "Other")
    response = _mint(ee, parent, workspace=str(other.id))
    assert response.status_code == 403
    assert response.json()["code"] == "parent_key_invalid"
    # The right workspace is accepted.
    assert _mint(ee, parent, workspace=str(workspace.id)).status_code == 201
    # A parent of another organization, and a key that is no EE agent key.
    org2, owner2, workspace2 = _org("Other org")
    foreign = _parent(org2, workspace2, owner2)
    assert _mint(ee, foreign).json()["code"] == "parent_key_invalid"
    plain = AgentccAPIKey.no_workspace_objects.create(
        gateway_key_id="key_" + secrets.token_hex(12),
        name="console",
        organization=org,
        user=owner,
        status=AgentccAPIKey.ACTIVE,
    )
    assert _mint(ee, plain).json()["code"] == "parent_key_invalid"
    assert _mint(ee, _parent(org, workspace, owner)).status_code == 201
    assert len(gateway.created) == 2


def test_a_cap_above_the_workspace_cap_is_lowered_to_it(world):
    org, owner, workspace, ee, parent = world
    # The platform default budget is 50 USD.
    default = _mint(ee, parent).json()["result"]
    assert default["spend_cap_micros"] == 50_000_000
    above = _mint(ee, parent, spend_cap_micros=10**12).json()["result"]
    assert above["spend_cap_micros"] == 50_000_000
    below = _mint(ee, parent, spend_cap_micros=1_234_567).json()["result"]
    assert below["spend_cap_micros"] == 1_234_567
    policy.set_budget(
        org, workspace, __import__("decimal").Decimal("5.25"), "weekly", owner
    )
    capped = _mint(ee, parent, spend_cap_micros=10**12).json()["result"]
    assert capped["spend_cap_micros"] == 5_250_000
    stored = _grant_model().objects.get(pk=capped["grant_id"])
    assert stored.spend_cap_micros == 5_250_000


def test_the_answer_is_read_from_the_stored_row(world, monkeypatch):
    org, owner, workspace, ee, parent = world
    model = _grant_model()
    real_create = model.objects.create

    def store_normalised(**fields):
        fields["deployment_id"] = fields["deployment_id"] + "-stored"
        fields["spend_cap_micros"] = 777
        return real_create(**fields)

    monkeypatch.setattr(model.objects, "create", store_normalised)
    result = _mint(ee, parent, deployment="dep-1").json()["result"]
    assert result["deployment"] == "dep-1-stored"
    assert result["spend_cap_micros"] == 777
    row = model.objects.get(pk=result["grant_id"])
    assert (result["deployment"], result["spend_cap_micros"]) == (
        row.deployment_id,
        row.spend_cap_micros,
    )


# --- Who may call --------------------------------------------------------------


def test_a_user_session_and_the_wrong_credentials_are_refused(world, gateway):
    org, owner, workspace, ee, parent = world
    session = _bearer(owner)
    for call in (
        lambda c: c.post(_url(parent), {"deployment": "d"}, format="json"),
        lambda c: c.get(_url(parent)),
        lambda c: c.delete(_url(parent, "00000000-0000-0000-0000-000000000000")),
    ):
        assert call(session).status_code == 403
        assert call(APIClient()).status_code == 401
    bad = APIClient()
    bad.credentials(HTTP_X_API_KEY="ees_nope", HTTP_X_SECRET_KEY="nope")
    assert bad.post(_url(parent), {"deployment": "d"}, format="json").status_code == 401
    assert gateway.created == []


def test_the_routes_are_off_when_provisioning_is_off(world, settings):
    org, owner, workspace, ee, parent = world
    settings.EE_SERVICE_PROVISIONING_ENABLED = False
    assert _mint(ee, parent).status_code == 503


def test_an_idempotency_key_is_required(world, gateway):
    org, owner, workspace, ee, parent = world
    response = ee.post(_url(parent), {"deployment": "d"}, format="json")
    assert response.status_code == 400
    assert response.json()["code"] == "idempotency_key_invalid"
    assert gateway.created == []


# --- List and revoke -------------------------------------------------------------


def test_list_and_revoke_a_grant(world, gateway):
    org, owner, workspace, ee, parent = world
    one = _mint(ee, parent, deployment="dep-1").json()["result"]
    two = _mint(ee, parent, deployment="dep-2", revision=4).json()["result"]
    other_parent = _parent(org, workspace, owner)
    _mint(ee, other_parent, deployment="dep-3")

    listed = ee.get(_url(parent)).json()["result"]["grants"]
    assert {g["grant_id"] for g in listed} == {one["grant_id"], two["grant_id"]}
    assert all("key" not in g for g in listed)
    assert all(g["revoked_at"] is None for g in listed)

    response = ee.delete(_url(parent, one["grant_id"]), {"reason": "grant_rejected"}, format="json")
    assert response.status_code == 200, response.json()
    assert response.json()["result"] == {
        "grant_id": one["grant_id"],
        "agent_key_id": one["grant_id"],
        "revoked": True,
        "revoked_reason": "grant_rejected",
    }
    grant = _grant_model().objects.get(pk=one["grant_id"])
    assert grant.revoked_at is not None
    assert grant.api_key.status == AgentccAPIKey.REVOKED
    assert grant.api_key.gateway_key_id in gateway.revoked
    # The other grant, and the parent, stand.
    assert _grant_model().objects.get(pk=two["grant_id"]).revoked_at is None
    parent.refresh_from_db()
    assert parent.status == AgentccAPIKey.ACTIVE
    # A repeat is still fine; a grant of another parent or an unknown id is 404.
    assert ee.delete(_url(parent, one["grant_id"]), {"reason": "grant_rejected"}, format="json").status_code == 200
    assert ee.delete(_url(other_parent, two["grant_id"]), {"reason": "grant_rejected"}, format="json").status_code == 404
    assert (
        ee.delete(_url(parent, "00000000-0000-0000-0000-000000000000"), {"reason": "grant_rejected"}, format="json").status_code
        == 404
    )
    assert ee.delete(_url(parent, "not-a-uuid"), {"reason": "grant_rejected"}, format="json").status_code == 404
    unknown = AgentccAPIKey.no_workspace_objects.filter(pk=parent.pk).first()
    assert ee.get(f"/agentcc/agent-keys/key_{'0' * 24}/grants/").status_code == 404
    assert unknown is not None


def test_an_unconfirmed_gateway_revoke_is_503_but_revoked_here(world, gateway):
    org, owner, workspace, ee, parent = world
    one = _mint(ee, parent).json()["result"]
    gateway.revoke_status = 500
    response = ee.delete(_url(parent, one["grant_id"]), {"reason": "grant_rejected"}, format="json")
    assert response.status_code == 503
    assert response.json()["code"] == "gateway_sync_failed"
    grant = _grant_model().objects.get(pk=one["grant_id"])
    assert grant.revoked_at is not None
    assert grant.api_key.status == AgentccAPIKey.REVOKED
    gateway.revoke_status = None
    assert ee.delete(_url(parent, one["grant_id"]), {"reason": "grant_rejected"}, format="json").status_code == 200


def test_revoking_the_parent_revokes_its_grants(
    world, gateway, django_capture_on_commit_callbacks
):
    org, owner, workspace, ee, parent = world
    grants = [_mint(ee, parent, deployment=f"dep-{i}").json()["result"] for i in range(2)]
    other = _parent(org, workspace, owner)
    kept = _mint(ee, other).json()["result"]

    with django_capture_on_commit_callbacks(execute=True):
        response = ee.post(
            f"/agentcc/mcp/service/agent-keys/{parent.gateway_key_id}/revoke/",
            {},
            format="json",
        )
    assert response.status_code == 200, response.json()
    model = _grant_model()
    for made in grants:
        grant = model.objects.get(pk=made["grant_id"])
        assert grant.revoked_at is not None
        assert grant.api_key.status == AgentccAPIKey.REVOKED
        assert grant.api_key.gateway_key_id in gateway.revoked
    assert model.objects.get(pk=kept["grant_id"]).revoked_at is None
    # A revoked parent mints no more.
    assert _mint(ee, parent).json()["code"] == "parent_key_invalid"


def test_the_console_revoke_and_delete_of_the_parent_revoke_its_grants(world, gateway):
    org, owner, workspace, ee, parent = world
    model = _grant_model()
    first = _mint(ee, parent).json()["result"]
    auth_bridge.revoke_key(parent)
    assert model.objects.get(pk=first["grant_id"]).api_key.status == (
        AgentccAPIKey.REVOKED
    )
    second_parent = _parent(org, workspace, owner)
    second = _mint(ee, second_parent).json()["result"]
    auth_bridge.delete_key(second_parent)
    grant = model.objects.get(pk=second["grant_id"])
    assert grant.revoked_at is not None
    assert grant.api_key.status == AgentccAPIKey.REVOKED


def test_the_audited_actor_is_ee_and_grants_are_not_agent_keys(world, gateway):
    org, owner, workspace, ee, parent = world
    live_before = policy.live_agent_keys(org).count()
    result = _mint(ee, parent, deployment="dep-1").json()["result"]
    # FA-4 adds the grant caps: a grant never counts toward the agent-key cap.
    assert policy.live_agent_keys(org).count() == live_before
    row = AuditLog.objects.get(
        organization=org, action="agentcc.ee_deployment_grant.minted"
    )
    assert row.metadata["actor"] == "omega-ee"
    assert row.metadata["deployment"] == "dep-1"
    assert result["key"] not in str(row.metadata)


# --- Repair r1 (lens #6441) -----------------------------------------------------


def _live_grant_keys(grants):
    model = _grant_model()
    return [model.objects.get(pk=g["grant_id"]) for g in grants]


def _assert_dead(grant, gateway):
    assert grant.revoked_at is not None
    assert grant.api_key.status == AgentccAPIKey.REVOKED
    assert grant.api_key.gateway_key_id in gateway.revoked


def test_revoking_ees_credential_revokes_every_grant(world, gateway):
    """S1: revoke_credential revokes the parents with a bulk update; the grants
    minted from them die with them, in the same transaction, and the gateway
    is told."""
    org, owner, workspace, ee, parent = world
    second = _parent(org, workspace, owner)
    made = [
        _mint(ee, parent, deployment="dep-1").json()["result"],
        _mint(ee, second, deployment="dep-2").json()["result"],
    ]
    other_org, other_owner, other_ws = _org("Other org")
    other_ee, _ = _ee(other_org, other_owner)
    other_parent = _parent(other_org, other_ws, other_owner)
    kept = _mint(other_ee, other_parent).json()["result"]

    result = provisioning.revoke_credential(org, owner)
    assert result.gateway_synced
    for grant in _live_grant_keys(made):
        _assert_dead(grant, gateway)
    # Another org's grants are untouched.
    assert _grant_model().objects.get(pk=kept["grant_id"]).revoked_at is None


def test_retiring_ee_credentials_revokes_every_grant(world, gateway, settings):
    """S1: retire_ee_credentials (the operator retirement) revokes grants too,
    and its gateway readback covers their keys."""
    org, owner, workspace, ee, parent = world
    made = [_mint(ee, parent, deployment=f"dep-{i}").json()["result"] for i in range(2)]
    settings.EE_SERVICE_PROVISIONING_ENABLED = False

    result = ee_credential_retirement.retire_ee_credentials()
    assert result["gateway_pending"] == 0
    for grant in _live_grant_keys(made):
        _assert_dead(grant, gateway)
    # A repeat is safe.
    assert ee_credential_retirement.retire_ee_credentials()["gateway_pending"] == 0


def test_the_grant_mint_does_not_depend_on_the_ownerless_agent_key_switch(
    world, gateway, monkeypatch
):
    """The ownerless agent-key mint stays refused while the switch is off; the
    grant mint (a person's assertion, owned by that person) works either way, and
    list and revoke stay available."""
    org, owner, workspace, ee, parent = world
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: False)
    monkeypatch.setattr(provisioning, "broker_enabled", lambda: False)

    made = _mint(ee, parent)
    assert made.status_code == 201, made.content
    made = made.json()["result"]
    refused = ee.post(
        "/agentcc/mcp/service/agent-keys/",
        {"workspace": str(workspace.id)},
        format="json",
        HTTP_IDEMPOTENCY_KEY="00000000-0000-7000-8000-000000000000",
    )
    assert refused.status_code == 409
    assert refused.json()["code"] == "feature_unavailable_733"

    assert ee.get(_url(parent)).status_code == 200
    assert ee.delete(_url(parent, made["grant_id"]), {"reason": "grant_rejected"}, format="json").status_code == 200


def test_the_mint_off_switch_refuses_the_mint_and_spends_nothing(world, gateway, settings):
    org, owner, workspace, ee, parent = world
    settings.EE_DEPLOYMENT_GRANT_MINT_ENABLED = False
    key = _idem()
    refused = _mint(ee, parent, key=key)
    assert refused.status_code == 409
    assert refused.json()["code"] == "feature_unavailable_733"
    # Refused before the assertion and the body are read.
    bare = ee.post(_url(parent), {}, format="json")
    assert bare.status_code == 409
    assert gateway.created == []
    assert _grant_model().objects.count() == 0
    # No jti was spent and the idempotency key is free: the same request works once it is on.
    settings.EE_DEPLOYMENT_GRANT_MINT_ENABLED = True
    assert _mint(ee, parent, key=key).status_code == 201


def test_the_mint_off_switch_leaves_list_and_revoke_available(world, gateway, settings):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    settings.EE_DEPLOYMENT_GRANT_MINT_ENABLED = False
    assert ee.get(_url(parent)).status_code == 200
    response = ee.delete(_url(parent, made["grant_id"]), {"reason": "grant_rejected"}, format="json")
    assert response.status_code == 200


def test_the_mint_is_on_when_the_off_switch_is_absent(world, settings):
    org, owner, workspace, ee, parent = world
    if hasattr(settings, "EE_DEPLOYMENT_GRANT_MINT_ENABLED"):
        del settings.EE_DEPLOYMENT_GRANT_MINT_ENABLED
    assert _mint(ee, parent).status_code == 201


@pytest.mark.parametrize("value", [None, 0, "", "true", "True", "false", 1, [], {}])
def test_a_non_boolean_off_switch_value_fails_closed(world, gateway, settings, value):
    org, owner, workspace, ee, parent = world
    settings.EE_DEPLOYMENT_GRANT_MINT_ENABLED = value
    assert _mint(ee, parent).status_code == 409
    assert gateway.created == []


def test_a_console_patch_cannot_extend_a_grant_keys_expiry(world):
    """S3a: the 7-day clamp holds against a user session."""
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    grant = _grant_model().objects.get(pk=made["grant_id"])
    admin = _bearer(owner)
    url = f"/agentcc/api-keys/{grant.api_key.id}/"
    before = grant.api_key.expires_at
    later = (before + timedelta(days=60)).isoformat()
    sooner = (before - timedelta(days=1)).isoformat()
    for expires_at in (None, later):
        response = admin.patch(url, {"expires_at": expires_at}, format="json")
        assert response.status_code == 400, response.content[:300]
        assert policy.EXPIRY_FIXED in response.content.decode()
    grant.api_key.refresh_from_db()
    assert grant.api_key.expires_at == before
    # Bringing it forward is allowed, as for an agent key.
    assert admin.patch(url, {"expires_at": sooner}, format="json").status_code == 200


def test_grant_keys_are_not_loaded_into_the_gateway_when_provisioning_is_off(
    world, settings
):
    """S3c: as EE-bound agent keys, grant keys are left out of the keys the
    gateway loads while provisioning is off."""
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    grant = _grant_model().objects.get(pk=made["grant_id"])
    assert auth_bridge.gateway_loadable_keys().filter(pk=grant.api_key.pk).exists()
    settings.EE_SERVICE_PROVISIONING_ENABLED = False
    assert not auth_bridge.gateway_loadable_keys().filter(pk=grant.api_key.pk).exists()
    assert not auth_bridge.gateway_loadable_keys(org).filter(pk=grant.api_key.pk).exists()


def test_a_replay_naming_another_workspace_is_422_not_409(world):
    """S5: the workspace is part of the input identity."""
    org, owner, workspace, ee, parent = world
    other = _workspace(org, owner, "Other")
    key = _idem()
    assert _mint(ee, parent, key, workspace=str(workspace.id)).status_code == 201
    again = _mint(ee, parent, key, workspace=str(workspace.id))
    assert again.status_code == 409
    moved = _mint(ee, parent, key, workspace=str(other.id))
    assert moved.status_code == 422
    assert moved.json()["code"] == "idempotency_key_reused"

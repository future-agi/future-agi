"""CN22, EE's service credential, re-enabled for launch under fi-security's
CN-0..CN-7 (CN22-EE-SERVICE-CREDENTIAL-LAUNCH-REENABLE-CONDITIONS-r1).

CN-0 is the original cause: the EE broker mints OWNERLESS agent keys, which
KI-733's F2 cannot admit, so the whole broker was switched off. The switch is
split: EE's service credentials (issue, rotate, revoke, authenticate; the
EE-side routes below) are a real switch, ON by default; ownerless agent-key
minting stays OFF whatever it says.

Tests marked PIN describe behaviour the base already has; the others fail on
the base bytes (RED). Service credentials are exercised through the one
EE-side route that needs no agent key: the workspace's agent-key list.
"""

import hashlib
import secrets
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIClient
from rest_framework.views import APIView
from structlog.testing import capture_logs

from accounts.models import Organization
from accounts.models.audit_log import AuditLog
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey
from agentcc.models.mcp_service_provisioning import (
    AgentccEEAgentKey,
    AgentccEEServiceCredential,
)
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.tests.test_mcp_service_provisioning import (
    CREDENTIAL,
    ENSURE,
    KEYS,
    REVOKE_CREDENTIAL,
    ROTATE,
    FakeGateway,
    _bearer,
    _client,
    _member,
    _org,
    _seed,
    uuid7,
)
from agentcc.views import mcp_service_provisioning as views

Status = AgentccEEServiceCredential.Status


class OutsideTheAllowlistView(APIView):
    """A route nobody put on EE's allowlist, with EE's own authentication."""

    authentication_classes = [views.EEServiceCredentialAuthentication]
    permission_classes = [views.IsEEServiceCredential]

    def get(self, request):
        return Response({"reached": True})


urlpatterns = [
    path("agentcc/outside/", OutsideTheAllowlistView.as_view(), name="outside"),
    path("agentcc/", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("tfc.urls")),
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]


@pytest.fixture
def gateway(monkeypatch):
    fake = FakeGateway()
    for target in (
        "agentcc.services.auth_bridge.get_gateway_client",
        "agentcc.services.config_push.get_gateway_client",
        "agentcc.services.mcp_service_provisioning.get_gateway_client",
    ):
        monkeypatch.setattr(target, lambda: fake)
    return fake


def _keys_url(workspace):
    return f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-keys/"


def _issue(org, owner):
    """EE's client with a credential an Owner issued, under the default
    switch (nothing set)."""
    issued = provisioning.issue_credential(org, owner)
    return _client(issued.credential.api_key, issued.secret), issued


def _digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


# --- CN-0: the original cause ------------------------------------------------


@pytest.mark.parametrize("route", ["mint", "ensure"])
def test_cn0_ownerless_agent_key_never_minted(gateway, monkeypatch, route):
    """With EE's credential switch ON (its default), and the old broker
    switch forced ON as it was before the split, no path makes a gateway key
    without a live person owner: mint and ensure stay 409
    feature_unavailable_733. On the pre-fix bytes the monkeypatch alone
    turns the broker on and MintAgentKeyView creates user=None keys."""
    monkeypatch.setattr(provisioning, "broker_enabled", lambda: True, raising=False)
    org, owner, workspace = _org()
    _seed(org)
    ee, _ = _issue(org, owner)
    if route == "mint":
        response = ee.post(
            KEYS,
            {"workspace": str(workspace.id)},
            format="json",
            HTTP_IDEMPOTENCY_KEY=uuid7(),
        )
    else:
        response = ee.post(
            ENSURE,
            {
                "workspace": str(workspace.id),
                "connection_id": "c1",
                "servers": ["github"],
                "mode": "agent",
                "agent_key_id": "key_" + secrets.token_hex(12),
            },
            format="json",
        )
    assert response.status_code == 409, response.json()
    assert response.json()["code"] == "feature_unavailable_733"
    assert not AgentccEEAgentKey.objects.exists()
    assert not AgentccAPIKey.no_workspace_objects.filter(user__isnull=True).exists()
    assert gateway.created == []


def test_cn0_the_agent_key_switch_is_not_a_setting(settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    assert provisioning.ee_service_credentials_enabled() is True
    assert provisioning.agent_key_minting_enabled() is False
    with pytest.raises(provisioning.ProvisioningError) as refused:
        provisioning.require_agent_key_minting()
    assert (refused.value.status, refused.value.code) == (
        409,
        "feature_unavailable_733",
    )


def test_cn0_the_credential_switch_is_on_by_default():
    """Nothing is set: an Owner can issue, rotate and revoke (it was 409
    feature_unavailable_733 for every call before the split)."""
    org, owner, _ = _org()
    admin = _bearer(owner)
    assert provisioning.ee_service_credentials_enabled() is True
    issued = admin.post(CREDENTIAL)
    assert issued.status_code == 201, issued.json()
    assert admin.post(ROTATE).status_code == 201
    assert admin.post(REVOKE_CREDENTIAL).status_code == 200


# --- CN-1: scope ---------------------------------------------------------------


def test_cn1_the_credential_authenticates_only_the_allowlist():
    org, owner, workspace = _org()
    ee, _ = _issue(org, owner)
    assert ee.get(_keys_url(workspace)).status_code == 200
    refused = ee.get("/agentcc/outside/")
    assert refused.status_code == 403, refused.content
    assert refused.json()["code"] == "permission_denied"
    assert "reached" not in refused.json()


def test_cn1_the_allowlist_is_exactly_the_service_routes():
    from django.urls import get_resolver

    names = {
        entry.name
        for entry in get_resolver("agentcc.urls_mcp_service_provisioning").url_patterns
    }
    admin_only = {
        "agentcc-mcp-service-credential",
        "agentcc-mcp-service-credential-rotate",
        "agentcc-mcp-service-credential-revoke",
        "agentcc-mcp-service-agent-key-policy",
        "agentcc-mcp-service-agent-key-refusals",
        "agentcc-deployment-grant-parent-adopt",
    }
    # Composed with T9 and the FA-1 grant routes: every allowlisted name is a route in this urlconf, and
    # every route but the admin-only ones is allowlisted.
    assert views.SERVICE_ROUTE_ALLOWLIST == names - admin_only


def test_cn1_the_org_comes_from_the_credential_never_the_request():
    """PIN. A credential of one org gets 404 for another org's workspace
    (the same answer as an unknown one), whatever the request names."""
    org_a, owner_a, workspace_a = _org("A")
    org_b, _, workspace_b = _org("B")
    _, issued = _issue(org_a, owner_a)
    ee = _client(
        issued.credential.api_key,
        issued.secret,
        HTTP_X_ORGANIZATION_ID=str(org_b.id),
    )
    assert ee.get(_keys_url(workspace_a)).status_code == 200
    other = ee.get(_keys_url(workspace_b))
    unknown = ee.get(f"/agentcc/mcp/service/workspaces/{uuid.uuid4()}/agent-keys/")
    assert other.status_code == unknown.status_code == 404
    assert other.json() == unknown.json()


def test_cn1_the_workspace_is_read_fresh_on_every_request():
    """PIN. A workspace deactivated between two calls is refused on the
    second: no cache holds the first answer."""
    org, owner, workspace = _org()
    ee, _ = _issue(org, owner)
    assert ee.get(_keys_url(workspace)).status_code == 200
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)
    assert ee.get(_keys_url(workspace)).status_code == 404


def test_cn1_one_active_credential_per_org():
    """PIN. A second issue is 409, so there is one credential per org."""
    org, owner, _ = _org()
    _issue(org, owner)
    with pytest.raises(provisioning.ProvisioningError) as refused:
        provisioning.issue_credential(org, owner)
    assert refused.value.status == 409


# --- CN-2: issuance --------------------------------------------------------------


def test_cn2_only_a_signed_in_owner_or_admin_issues():
    """PIN. A member, EE's own pair and no sign-in at all cannot issue."""
    org, owner, workspace = _org()
    ee, _ = _issue(org, owner)
    provisioning.revoke_credential(org, owner)
    member = _member(org, workspace)
    assert _bearer(member).post(CREDENTIAL).status_code == 403
    assert APIClient().post(CREDENTIAL).status_code in (401, 403)
    ee_pair = _issue(org, owner)[0]
    assert ee_pair.post(CREDENTIAL).status_code in (401, 403)
    assert AgentccEEServiceCredential.objects.filter(status=Status.ACTIVE).count() == 1


def test_cn2_the_secret_is_shown_once_and_only_its_digest_is_kept():
    org, owner, _ = _org()
    admin = _bearer(owner)
    response = admin.post(CREDENTIAL)
    assert response.status_code == 201 and response["Cache-Control"] == "no-store"
    issued = response.json()["result"]
    row = AgentccEEServiceCredential.objects.get(pk=issued["id"])
    assert row.secret_hash == _digest(issued["secret_key"])
    assert issued["secret_key"] not in str(
        AgentccEEServiceCredential.objects.filter(pk=row.pk).values().get()
    )
    again = admin.get(CREDENTIAL).json()["result"]
    assert "secret_key" not in again
    assert issued["secret_key"] not in str(again)


def test_cn2_a_planted_secret_never_reaches_logs_audit_or_errors():
    org, owner, workspace = _org()
    admin = _bearer(owner)
    planted = "PLANTED-" + secrets.token_hex(16)
    with capture_logs() as logs:
        issued = admin.post(CREDENTIAL).json()["result"]
        wrong = _client(issued["api_key"], planted).get(_keys_url(workspace))
        right = _client(issued["api_key"], issued["secret_key"]).get(
            _keys_url(workspace)
        )
        admin.post(ROTATE, {"overlap_seconds": 60}, format="json")
        admin.post(REVOKE_CREDENTIAL)
    assert wrong.status_code == 401 and right.status_code == 200
    logged = str(logs)
    audited = str(
        [[a.metadata, a.changes] for a in AuditLog.objects.filter(organization=org)]
    )
    for value in (planted, issued["secret_key"]):
        assert value not in logged
        assert value not in audited
        assert value not in wrong.content.decode()
        assert value not in right.content.decode()


# --- CN-3: rotation ------------------------------------------------------------


def test_cn3_a_credential_lives_at_most_30_days():
    org, owner, _ = _org()
    before = timezone.now()
    _, issued = _issue(org, owner)
    expires = issued.credential.expires_at
    assert expires is not None
    assert before + timedelta(days=29) < expires <= timezone.now() + timedelta(days=30)
    assert provisioning.CREDENTIAL_TTL <= timedelta(days=30)


def test_cn3_an_expired_credential_is_refused():
    org, owner, workspace = _org()
    ee, issued = _issue(org, owner)
    assert ee.get(_keys_url(workspace)).status_code == 200
    AgentccEEServiceCredential.objects.filter(pk=issued.credential.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    refused = ee.get(_keys_url(workspace))
    assert refused.status_code == 401
    assert provisioning.authenticate(issued.credential.api_key, issued.secret) is None


def test_cn3_a_rotation_without_overlap_stops_the_old_one_at_once():
    """PIN of the default, as the lifecycle test has always said."""
    org, owner, workspace = _org()
    ee_old, old = _issue(org, owner)
    new = provisioning.rotate_credential(org, owner)
    assert ee_old.get(_keys_url(workspace)).status_code == 401
    assert (
        _client(new.credential.api_key, new.secret)
        .get(_keys_url(workspace))
        .status_code
        == 200
    )


def test_cn3_the_overlap_keeps_the_old_one_then_revokes_its_digest():
    org, owner, workspace = _org()
    ee_old, old = _issue(org, owner)
    new = provisioning.rotate_credential(org, owner, overlap=timedelta(hours=24))
    ee_new = _client(new.credential.api_key, new.secret)
    assert ee_old.get(_keys_url(workspace)).status_code == 200
    assert ee_new.get(_keys_url(workspace)).status_code == 200
    row = AgentccEEServiceCredential.objects.get(pk=old.credential.pk)
    assert row.status == Status.ROTATED
    assert row.overlap_until - row.rotated_at <= timedelta(hours=24)
    # The overlap ends: the old pair is refused and its row is revoked.
    AgentccEEServiceCredential.objects.filter(pk=row.pk).update(
        overlap_until=timezone.now() - timedelta(seconds=1)
    )
    assert ee_old.get(_keys_url(workspace)).status_code == 401
    row.refresh_from_db()
    assert row.status == Status.REVOKED and row.revoked_at is not None
    assert ee_new.get(_keys_url(workspace)).status_code == 200


def test_cn3_the_overlap_is_at_most_24_hours():
    org, owner, _ = _org()
    admin = _bearer(owner)
    _issue(org, owner)
    for seconds in (86401, -1):
        response = admin.post(ROTATE, {"overlap_seconds": seconds}, format="json")
        assert response.status_code == 400, response.json()
    with pytest.raises(provisioning.ProvisioningError) as refused:
        provisioning.rotate_credential(
            org, owner, overlap=timedelta(hours=24, seconds=1)
        )
    assert refused.value.status == 400
    assert AgentccEEServiceCredential.objects.filter(status=Status.ACTIVE).count() == 1
    ok = admin.post(ROTATE, {"overlap_seconds": 86400}, format="json")
    assert ok.status_code == 201 and ok.json()["result"]["status"] == "active"


def test_cn3_the_sweep_revokes_every_lapsed_overlap():
    org, owner, _ = _org()
    _, old = _issue(org, owner)
    provisioning.rotate_credential(org, owner, overlap=timedelta(hours=1))
    assert provisioning.revoke_lapsed_credentials() == 0
    later = timezone.now() + timedelta(hours=2)
    assert provisioning.revoke_lapsed_credentials(now=later) == 1
    assert (
        AgentccEEServiceCredential.objects.get(pk=old.credential.pk).status
        == Status.REVOKED
    )


def test_cn3_rotation_is_audited_without_a_value():
    org, owner, _ = _org()
    _, old = _issue(org, owner)
    new = provisioning.rotate_credential(org, owner, overlap=timedelta(minutes=5))
    rows = list(
        AuditLog.objects.filter(
            organization=org, action=provisioning.AUDIT_CREDENTIAL_ROTATED
        )
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.actor == owner
    assert row.metadata["replaces"] == old.credential.api_key
    assert row.metadata["overlap_seconds"] == 300
    dumped = str([row.metadata, row.changes])
    for value in (old.secret, new.secret, _digest(old.secret), _digest(new.secret)):
        assert value not in dumped


# --- CN-4: revocation ----------------------------------------------------------


def test_cn4_a_revocation_is_effective_at_once_with_no_cache():
    """PIN. Another replica's revocation (a write the first process did not
    make) is seen by the very next request: every request reads the row, and
    the cache bound is 30 seconds at most."""
    org, owner, workspace = _org()
    ee, issued = _issue(org, owner)
    assert ee.get(_keys_url(workspace)).status_code == 200
    assert provisioning.MAX_CREDENTIAL_CACHE <= timedelta(seconds=30)
    with CaptureQueriesContext(connection) as queries:
        provisioning.authenticate(issued.credential.api_key, issued.secret)
    assert any("agentcc_ee_service_credential" in q["sql"] for q in queries)
    AgentccEEServiceCredential.objects.filter(pk=issued.credential.pk).update(
        status=Status.REVOKED, revoked_at=timezone.now()
    )
    assert ee.get(_keys_url(workspace)).status_code == 401


def test_cn4_the_owner_revokes_and_the_org_deletion_takes_the_credential():
    org, owner, workspace = _org()
    ee, issued = _issue(org, owner)
    assert _bearer(owner).post(REVOKE_CREDENTIAL).status_code == 200
    assert ee.get(_keys_url(workspace)).status_code == 401
    ee2, issued2 = _issue(org, owner)
    Organization.objects.filter(pk=org.pk).delete()
    assert not AgentccEEServiceCredential.objects.filter(
        pk=issued2.credential.pk
    ).exists()
    assert provisioning.authenticate(issued2.credential.api_key, issued2.secret) is None


def test_cn4_a_row_revoked_by_the_733_off_switch_stays_revoked(settings):
    """Rows the migration 0058 or the 733 off-switch revoked never
    authenticate again after the switch is ON, and issuing or rotating makes
    new rows rather than reusing them."""
    org, owner, workspace = _org()
    secret = secrets.token_urlsafe(32)
    revoked = AgentccEEServiceCredential.objects.create(
        organization=org,
        api_key="ees_" + secrets.token_hex(16),
        secret_hash=_digest(secret),
        status=Status.REVOKED,
        revoked_at=timezone.now(),
    )
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    assert provisioning.authenticate(revoked.api_key, secret) is None
    assert _client(revoked.api_key, secret).get(_keys_url(workspace)).status_code == 401
    admin = _bearer(owner)
    fresh = admin.post(CREDENTIAL).json()["result"]
    assert fresh["api_key"] != revoked.api_key
    admin.post(ROTATE)
    revoked.refresh_from_db()
    assert revoked.status == Status.REVOKED
    assert provisioning.authenticate(revoked.api_key, secret) is None


def test_cn4_the_retirement_still_revokes_and_stays_revoked(settings):
    from agentcc.services.ee_credential_retirement import retire_ee_credentials

    org, owner, workspace = _org()
    _, issued = _issue(org, owner)
    settings.EE_SERVICE_PROVISIONING_ENABLED = False
    retire_ee_credentials()
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    assert provisioning.authenticate(issued.credential.api_key, issued.secret) is None
    assert (
        AgentccEEServiceCredential.objects.get(pk=issued.credential.pk).status
        == Status.REVOKED
    )


# --- CN-5: server side -----------------------------------------------------------


def test_cn5_the_digest_is_compared_in_constant_time(monkeypatch):
    """PIN, for a known key, a wrong secret and an unknown key alike."""
    org, owner, _ = _org()
    _, issued = _issue(org, owner)
    calls = []
    real = provisioning.hmac.compare_digest
    monkeypatch.setattr(
        provisioning.hmac,
        "compare_digest",
        lambda a, b: calls.append(1) or real(a, b),
    )
    assert provisioning.authenticate(issued.credential.api_key, issued.secret)
    assert provisioning.authenticate(issued.credential.api_key, "wrong") is None
    assert provisioning.authenticate("ees_unknown", "wrong") is None
    assert len(calls) == 3


def test_cn5_there_is_a_rate_limit_per_credential(monkeypatch):
    from django.core.cache import cache

    org, owner, workspace = _org()
    ee, _ = _issue(org, owner)
    other_org, other_owner, other_workspace = _org("Other")
    other, _ = _issue(other_org, other_owner)
    cache.clear()
    monkeypatch.setattr(views.EEServiceCredentialThrottle, "rate", "2/min")
    statuses = [ee.get(_keys_url(workspace)).status_code for _ in range(3)]
    assert statuses == [200, 200, 429]
    refused = ee.get(_keys_url(workspace))
    assert refused.status_code == 429
    assert "ees_" not in refused.content.decode()
    # One credential's limit is not another's.
    assert other.get(_keys_url(other_workspace)).status_code == 200
    cache.clear()


def test_cn5_every_refusal_is_value_free_and_does_not_enumerate():
    org, owner, workspace = _org()
    ee, issued = _issue(org, owner)
    revoked_org, revoked_owner, _ = _org("Revoked")
    _, gone = _issue(revoked_org, revoked_owner)
    provisioning.revoke_credential(revoked_org, revoked_owner)
    bodies = []
    for client in (
        _client(issued.credential.api_key, "wrong-secret-value"),
        _client("ees_" + secrets.token_hex(16), issued.secret),
        _client(gone.credential.api_key, gone.secret),
    ):
        response = client.get(_keys_url(workspace))
        assert response.status_code == 401
        bodies.append(response.json())
        text = response.content.decode()
        for value in (
            issued.credential.api_key,
            issued.secret,
            gone.secret,
            str(org.id),
            "wrong-secret-value",
        ):
            assert value not in text
    assert bodies[0] == bodies[1] == bodies[2]


# --- CN-7: the switch ------------------------------------------------------------


def test_cn7_off_refuses_new_calls_and_revokes_nothing(settings):
    org, owner, workspace = _org()
    ee, issued = _issue(org, owner)
    admin = _bearer(owner)
    settings.EE_SERVICE_PROVISIONING_ENABLED = False
    for response in (
        admin.post(CREDENTIAL),
        admin.post(ROTATE),
        ee.get(_keys_url(workspace)),
    ):
        assert response.status_code == 503
        assert response.json()["code"] == "feature_unavailable"
    with pytest.raises(provisioning.ProvisioningError) as refused:
        provisioning.issue_credential(org, owner)
    assert (refused.value.status, refused.value.code) == (
        409,
        "feature_unavailable_733",
    )
    # Nothing was revoked, rotated or expired on the way.
    row = AgentccEEServiceCredential.objects.get(pk=issued.credential.pk)
    assert row.status == Status.ACTIVE and row.revoked_at is None
    assert provisioning.authenticate(issued.credential.api_key, issued.secret) is None
    # ON again: the same credential works.
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    assert ee.get(_keys_url(workspace)).status_code == 200


def test_cn7_a_non_boolean_setting_fails_closed(settings):
    for value in ("true", 1, None):
        settings.EE_SERVICE_PROVISIONING_ENABLED = value
        assert provisioning.ee_service_credentials_enabled() is False


# --- S1 repair (lens #8540): CN-4 overlap revoke, CN-3 expired, CN-5 order ---


def test_cn4_revoke_cuts_off_the_active_and_the_overlap_row_at_once():
    org, owner, workspace = _org()
    ee_old, old = _issue(org, owner)
    new = provisioning.rotate_credential(org, owner, overlap=timedelta(hours=24))
    ee_new = _client(new.credential.api_key, new.secret)
    assert ee_old.get(_keys_url(workspace)).status_code == 200
    revoked = _bearer(owner).post(REVOKE_CREDENTIAL)
    assert revoked.status_code == 200, revoked.content
    assert ee_old.get(_keys_url(workspace)).status_code == 401
    assert ee_new.get(_keys_url(workspace)).status_code == 401
    assert not AgentccEEServiceCredential.objects.filter(
        organization=org, status__in=(Status.ACTIVE, Status.ROTATED)
    ).exists()


def test_cn4_revoke_with_only_an_overlap_row_left_succeeds_and_is_refused():
    org, owner, workspace = _org()
    ee_old, old = _issue(org, owner)
    provisioning.rotate_credential(org, owner, overlap=timedelta(hours=24))
    AgentccEEServiceCredential.objects.filter(
        organization=org, status=Status.ACTIVE
    ).update(status=Status.REVOKED, revoked_at=timezone.now())
    assert ee_old.get(_keys_url(workspace)).status_code == 200
    revoked = _bearer(owner).post(REVOKE_CREDENTIAL)
    assert revoked.status_code == 200, revoked.content
    assert ee_old.get(_keys_url(workspace)).status_code == 401
    assert (
        AgentccEEServiceCredential.objects.get(pk=old.credential.pk).status
        == Status.REVOKED
    )


def test_cn4_revoke_leaves_a_lapsed_overlap_row_alone_and_404s_with_nothing_live():
    org, owner, _ = _org()
    _, old = _issue(org, owner)
    provisioning.rotate_credential(org, owner)  # no overlap
    provisioning.revoke_credential(org, owner)
    with pytest.raises(provisioning.ProvisioningError) as refused:
        provisioning.revoke_credential(org, owner)
    assert refused.value.status == 404


def test_cn3_an_expired_active_credential_is_not_current_so_issue_succeeds():
    org, owner, workspace = _org()
    ee_old, old = _issue(org, owner)
    AgentccEEServiceCredential.objects.filter(pk=old.credential.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    issued = provisioning.issue_credential(org, owner)  # no manual rotate
    assert ee_old.get(_keys_url(workspace)).status_code == 401
    assert (
        _client(issued.credential.api_key, issued.secret)
        .get(_keys_url(workspace))
        .status_code
        == 200
    )
    assert (
        AgentccEEServiceCredential.objects.get(pk=old.credential.pk).status
        == Status.REVOKED
    )


def test_cn5_the_attempt_limit_runs_before_the_digest_compare(monkeypatch):
    from django.core.cache import cache

    org, owner, workspace = _org()
    ee, issued = _issue(org, owner)
    cache.clear()
    monkeypatch.setattr(provisioning, "ATTEMPT_RATE", 3)
    api_key = issued.credential.api_key
    guesses = [
        _client(api_key, "wrong-" + str(i)).get(_keys_url(workspace)).status_code
        for i in range(5)
    ]
    assert guesses[:3] == [401, 401, 401]
    assert guesses[3:] == [429, 429]

    def boom(*_a, **_k):
        raise AssertionError("digest compared after the limit")

    monkeypatch.setattr(provisioning.hmac, "compare_digest", boom)
    assert _client(api_key, "wrong-x").get(_keys_url(workspace)).status_code == 429
    # The right secret is throttled too once the key id is over its limit.
    assert ee.get(_keys_url(workspace)).status_code == 429
    # Another key id is unaffected (its own refusal, not a 429).
    monkeypatch.undo()
    assert _client("ees_other", "x").get(_keys_url(workspace)).status_code == 401
    cache.clear()


# --- composed-branch conditions (fi-security P3s) ------------------------------


def test_cn5_someone_guessing_at_a_key_id_cannot_lock_its_holder_out(monkeypatch):
    from django.core.cache import cache

    org, owner, workspace = _org()
    ee, issued = _issue(org, owner)
    cache.clear()
    monkeypatch.setattr(provisioning, "ATTEMPT_RATE", 3)
    attacker = _client(issued.credential.api_key, "wrong")
    codes = [
        attacker.get(_keys_url(workspace), REMOTE_ADDR="203.0.113.7").status_code
        for _ in range(5)
    ]
    assert codes[:3] == [401, 401, 401]
    assert codes[3:] == [429, 429]
    # The holder, from its own address, is not locked out by the guesses...
    assert ee.get(_keys_url(workspace), REMOTE_ADDR="198.51.100.2").status_code == 200
    # ...while the guesser's address stays throttled.
    assert (
        attacker.get(_keys_url(workspace), REMOTE_ADDR="203.0.113.7").status_code == 429
    )
    cache.clear()


def test_cn5_successful_calls_do_not_count_against_the_limit(monkeypatch):
    from django.core.cache import cache

    org, owner, workspace = _org()
    ee, _ = _issue(org, owner)
    cache.clear()
    monkeypatch.setattr(provisioning, "ATTEMPT_RATE", 3)
    assert [ee.get(_keys_url(workspace)).status_code for _ in range(8)] == [200] * 8
    cache.clear()


def test_cn3_rotation_overlaps_do_not_stack():
    org, owner, workspace = _org()
    ee_a, a = _issue(org, owner)
    b = provisioning.rotate_credential(org, owner, overlap=timedelta(hours=24))
    ee_b = _client(b.credential.api_key, b.secret)
    assert ee_a.get(_keys_url(workspace)).status_code == 200  # A is in its overlap
    c = provisioning.rotate_credential(org, owner, overlap=timedelta(hours=24))
    ee_c = _client(c.credential.api_key, c.secret)
    # A's overlap ended the moment B was rotated out.
    assert ee_a.get(_keys_url(workspace)).status_code == 401
    assert (
        AgentccEEServiceCredential.objects.get(pk=a.credential.pk).status
        == Status.REVOKED
    )
    assert ee_b.get(_keys_url(workspace)).status_code == 200  # B, the newest overlap
    assert ee_c.get(_keys_url(workspace)).status_code == 200


def test_cn3_the_admin_get_shows_an_expired_credential_as_expired():
    org, owner, workspace = _org()
    _, issued = _issue(org, owner)
    admin = _bearer(owner)
    live = admin.get(CREDENTIAL)
    assert live.status_code == 200
    assert live.json()["result"]["status"] == "active"
    AgentccEEServiceCredential.objects.filter(pk=issued.credential.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    shown = admin.get(CREDENTIAL)
    assert shown.status_code == 200
    assert shown.json()["result"]["status"] == "expired"


def test_cn3_the_lapsed_credential_sweep_runs_on_a_schedule():
    from tfc.celery import celery_app

    entries = [
        e
        for e in celery_app.conf.beat_schedule.values()
        if e["task"] == "agentcc.revoke_lapsed_ee_credentials"
    ]
    assert len(entries) == 1 and 0 < entries[0]["schedule"] <= 900
    org, owner, workspace = _org()
    _, old = _issue(org, owner)
    provisioning.rotate_credential(org, owner, overlap=timedelta(hours=1))
    AgentccEEServiceCredential.objects.filter(pk=old.credential.pk).update(
        overlap_until=timezone.now() - timedelta(seconds=1)
    )
    from agentcc.tasks import revoke_lapsed_ee_credentials

    assert revoke_lapsed_ee_credentials() == 1
    assert (
        AgentccEEServiceCredential.objects.get(pk=old.credential.pk).status
        == Status.REVOKED
    )

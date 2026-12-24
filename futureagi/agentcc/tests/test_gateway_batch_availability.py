"""Batch jobs where this console cannot submit them.

The gateway read reports delegated_batch_available false, submit-batch refuses
before any gateway call, and a batch is read or cancelled by its ID as the
caller's organization (org_id) with the admin token. An ID not of a form the
gateway accepts is not found and never sent. Cancelling takes an organization
Owner or Admin; below Admin, a batch is read only by the user who submitted it.
"""

import uuid
from functools import partial
from unittest.mock import MagicMock, patch

import httpx
import pytest
from rest_framework import status

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.views.gateway import BATCH_CANCEL_ADMIN, AgentccGatewayViewSet
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

GATEWAY = "/agentcc/gateways/default/"
UNAVAILABLE_CODE = "feature_unavailable_733"
UNAVAILABLE_MESSAGE = (
    "Batch jobs can't be submitted from the console yet. Send them to the gateway "
    "with a gateway API key instead: POST /v1/batches."
)


def _health_client(health):
    client = MagicMock()
    if isinstance(health, Exception):
        client.health_check.side_effect = health
    else:
        client.health_check.return_value = health
    return client


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "path", ["/agentcc/gateways/", GATEWAY], ids=["list", "retrieve"]
)
@pytest.mark.parametrize(
    "health",
    [
        {"status": "ok"},
        {"status": "ok", "delegated_batch_available": True},
        GatewayClientError("unreachable"),
    ],
    ids=["healthy", "health-says-available", "unreachable"],
)
def test_gateway_read_reports_batch_submission_unavailable(auth_client, path, health):
    with patch(
        "agentcc.views.gateway.get_gateway_client",
        return_value=_health_client(health),
    ):
        response = auth_client.get(path)

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    gateway = result[0] if isinstance(result, list) else result
    assert gateway["delegated_batch_available"] is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("body", "caller_org"),
    [
        ({"requests": [{"model": "m"}]}, "org-a"),
        ({"requests": [{"model": "m"}], "max_concurrency": 2}, "org-a"),
        ({"requests": []}, "org-a"),
        ({"requests": [{"model": "m"}]}, ""),
    ],
    ids=["one-request", "with-concurrency", "no-requests", "no-organization"],
)
def test_batch_submission_is_refused_before_any_gateway_call(
    auth_client, body, caller_org
):
    with (
        patch("agentcc.views.gateway.get_gateway_client") as get_client,
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value=caller_org),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        response = auth_client.post(f"{GATEWAY}submit-batch/", body, format="json")

    get_client.assert_not_called()
    get_client.return_value.submit_batch.assert_not_called()
    cache.set.assert_not_called()
    assert response.status_code == status.HTTP_409_CONFLICT
    error = response.json()
    assert error["status"] is False
    assert error["code"] == UNAVAILABLE_CODE
    assert error["message"] == UNAVAILABLE_MESSAGE


# The forms of batch IDs the gateway accepts: batch- and 12 or 32 lowercase hex.
BATCH_ID = "batch-0123456789abcdef0123456789abcdef"
SHORT_BATCH_ID = "batch-0123456789ab"


def _lookup(auth_client, action, batch_id):
    if action == "get":
        # As data, so the client encodes the ID into the query string the way
        # a browser does (?, #, % and / arrive as sent).
        return auth_client.get(f"{GATEWAY}get-batch/", {"batch_id": batch_id})
    return auth_client.post(
        f"{GATEWAY}cancel-batch/", {"batch_id": batch_id}, format="json"
    )


def _record_gateway(monkeypatch, status_code, body):
    """Answer every gateway request with status_code and body; return the record."""
    sent = []

    def transport(request):
        sent.append(request)
        return httpx.Response(status_code, json=body)

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    return sent


# (action, gateway method, gateway path for a batch ID).
ACTIONS = [
    ("get", "GET", "/-/batches/{}"),
    ("cancel", "POST", "/-/batches/{}/cancel"),
]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "recorded_org", [None, "org-a"], ids=["unrecorded", "recorded"]
)
@pytest.mark.parametrize(
    "batch_id", [BATCH_ID, SHORT_BATCH_ID], ids=["32-hex", "12-hex"]
)
@pytest.mark.parametrize(
    ("action", "method", "path"), ACTIONS, ids=[a[0] for a in ACTIONS]
)
def test_get_and_cancel_ask_the_gateway_as_the_callers_organization(
    auth_client, monkeypatch, recorded_org, batch_id, action, method, path
):
    sent = _record_gateway(
        monkeypatch,
        200,
        {"batch_id": batch_id, "org_id": "org-a", "status": "completed"},
    )
    with (
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=GatewayClient("http://gateway.test", "admin-token"),
        ),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value="org-a"),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        cache.get.return_value = recorded_org
        response = _lookup(auth_client, action, batch_id)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["batch_id"] == batch_id
    (request,) = sent
    assert (request.method, request.url.path) == (method, path.format(batch_id))
    assert dict(request.url.params) == {"batch_id": batch_id, "org_id": "org-a"}
    assert request.headers["Authorization"] == "Bearer admin-token"
    assert "X-Agentcc-Batch-Owner" not in request.headers


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("action", "method", "path"), ACTIONS, ids=[a[0] for a in ACTIONS]
)
def test_a_batch_the_gateway_does_not_find_is_not_found(
    auth_client, monkeypatch, action, method, path
):
    """The gateway's 404 answers "Batch not found".

    Guards existing behaviour: passes with or without the ID form check.
    """
    sent = _record_gateway(monkeypatch, 404, {"error": "batch not found"})
    with (
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=GatewayClient("http://gateway.test", "admin-token"),
        ),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value="org-a"),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        cache.get.return_value = None
        response = _lookup(auth_client, action, BATCH_ID)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["message"] == "Batch not found"
    # The gateway was asked: the answer is its not-found, not the ID check.
    (request,) = sent
    assert (request.method, request.url.path) == (method, path.format(BATCH_ID))


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("recorded_org", "caller_org"),
    [(None, ""), ("org-b", "org-a")],
    ids=["no-organization", "another-organization"],
)
@pytest.mark.parametrize("action", ["get", "cancel"])
def test_get_and_cancel_do_not_ask_the_gateway_outside_the_callers_organization(
    auth_client, recorded_org, caller_org, action
):
    """A well-formed ID is still not looked up outside the caller's organization.

    Guards existing behaviour: passes with or without the ID form check.
    """
    with (
        patch("agentcc.views.gateway.get_gateway_client") as get_client,
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value=caller_org),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        cache.get.return_value = recorded_org
        response = _lookup(auth_client, action, BATCH_ID)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    # The ID passed the form check; the organization is what refused it.
    cache.get.assert_called_once_with(f"agentcc_batch:{BATCH_ID}")
    get_client.return_value.get_batch.assert_not_called()
    get_client.return_value.cancel_batch.assert_not_called()


# IDs not of a form the gateway accepts. Several, sent unquoted as a path
# segment, would name another gateway route or add a query or fragment.
UNSENT_IDS = [
    ("../keys", "parent-segment"),
    ("../orgs/configs", "parent-segment-to-org-configs"),
    ("../reload#", "parent-segment-and-fragment"),
    (f"{BATCH_ID}?org_id=org-b", "added-query"),
    ("%2e%2e/keys", "encoded-dots"),
    ("..%2Fkeys", "encoded-slash"),
    ("batch-0123456789ABCDEF0123456789ABCDEF", "uppercase-hex"),
    ("batch-0123456789abcdef0123456789abcde", "31-hex-digits"),
    ("batch-0123456789a", "11-hex-digits"),
    ("batch-0123456789abc", "13-hex-digits"),
    (f"{BATCH_ID}/../../keys", "valid-id-then-parent-segments"),
]

UNSENT_LOOKUPS = [
    pytest.param(action, batch_id, id=f"{action}-{name}")
    for action in ("get", "cancel")
    for batch_id, name in UNSENT_IDS
] + [
    # Get only: the cancel body's batch_id is a serializer CharField, which
    # trims surrounding whitespace, so on cancel this arrives as BATCH_ID.
    pytest.param("get", f"{BATCH_ID}\n", id="get-trailing-newline"),
]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(("action", "batch_id"), UNSENT_LOOKUPS)
def test_an_id_not_of_the_batch_form_is_not_found_and_never_sent(
    auth_client, monkeypatch, action, batch_id
):
    """The caller has an organization and the batch is unrecorded, so only the
    ID form check keeps the lookup from reaching the gateway."""
    sent = _record_gateway(
        monkeypatch, 200, {"batch_id": BATCH_ID, "status": "completed"}
    )
    with (
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=GatewayClient("http://gateway.test", "admin-token"),
        ),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value="org-a"),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        cache.get.return_value = None
        response = _lookup(auth_client, action, batch_id)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["message"] == "Batch not found"
    assert sent == []
    cache.get.assert_not_called()


def _actor_with_level(organization, workspace, role, level):
    """A new user of organization at role and level, and a signed-in client."""
    actor = User.objects.create_user(
        email=f"batch-{uuid.uuid4().hex}@futureagi.com",
        name="Batch User",
        organization=organization,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=actor,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=actor,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=actor)
    client.set_workspace(workspace)
    return actor, client


def _client_with_level(organization, workspace, role, level):
    """A signed-in client for a new user of organization at role and level."""
    return _actor_with_level(organization, workspace, role, level)[1]


# (role, level) of organization users below Admin.
BELOW_ADMIN = [
    (OrganizationRoles.MEMBER, Level.MEMBER),
    (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
]


def _own_batch(monkeypatch):
    """A recorded batch of the caller's organization, answered 200 by the gateway.

    Returns the gateway record and the patches that make the batch the caller's.
    """
    sent = _record_gateway(
        monkeypatch, 200, {"batch_id": BATCH_ID, "status": "cancelled"}
    )
    patches = (
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=GatewayClient("http://gateway.test", "admin-token"),
        ),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value="org-a"),
        patch("agentcc.views.gateway.cache"),
    )
    return sent, patches


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@pytest.mark.parametrize(("role", "level"), BELOW_ADMIN, ids=["member", "viewer"])
def test_cancel_below_admin_is_forbidden_and_never_sent(
    organization, workspace, monkeypatch, role, level
):
    """The batch is the caller's own organization's, so only a role check
    refuses it: without the check the cancel reaches the gateway and is 200.
    A Viewer is refused first by the gateway write permission."""
    client = _client_with_level(organization, workspace, role, level)
    sent, (gateway, org, cache_patch) = _own_batch(monkeypatch)
    with gateway, org, cache_patch as cache:
        cache.get.return_value = "org-a"
        response = _lookup(client, "cancel", BATCH_ID)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    if role == OrganizationRoles.MEMBER:
        assert response.json()["message"] == BATCH_CANCEL_ADMIN
    assert sent == []
    cache.get.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@pytest.mark.parametrize(("role", "level"), BELOW_ADMIN, ids=["member", "viewer"])
@pytest.mark.parametrize("own", [True, False], ids=["own-batch", "another-users"])
def test_get_below_admin_reaches_only_a_batch_the_caller_submitted(
    organization, workspace, monkeypatch, role, level, own
):
    """Guards existing behaviour: passes with or without the cancel role check.

    Below Admin, a batch is read only by the user recorded as its submitter;
    another user's batch is not found and never sent."""
    actor, client = _actor_with_level(organization, workspace, role, level)
    records = {
        f"agentcc_batch:{BATCH_ID}": "org-a",
        f"agentcc_batch_user:{BATCH_ID}": str(actor.id) if own else str(uuid.uuid4()),
    }
    sent, (gateway, org, cache_patch) = _own_batch(monkeypatch)
    with gateway, org, cache_patch as cache:
        cache.get.side_effect = records.get
        response = _lookup(client, "get", BATCH_ID)

    if not own:
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["message"] == "Batch not found"
        assert sent == []
        return
    assert response.status_code == status.HTTP_200_OK
    (request,) = sent
    assert request.method == "GET"
    assert dict(request.url.params) == {"batch_id": BATCH_ID, "org_id": "org-a"}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_an_admin_may_cancel(organization, workspace, monkeypatch):
    """Admin, the lowest role that may submit a batch, may cancel one. Guards
    the boundary: passes with or without the check, fails if it moves to Owner."""
    client = _client_with_level(
        organization, workspace, OrganizationRoles.ADMIN, Level.ADMIN
    )
    sent, (gateway, org, cache_patch) = _own_batch(monkeypatch)
    with gateway, org, cache_patch as cache:
        cache.get.return_value = "org-a"
        response = _lookup(client, "cancel", BATCH_ID)

    assert response.status_code == status.HTTP_200_OK
    (request,) = sent
    assert request.method == "POST"
    assert request.url.path == f"/-/batches/{BATCH_ID}/cancel"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("method", "raw_path", "params", "call"),
    [
        (
            "GET",
            b"/-/batches/..%2Fkeys",
            {"batch_id": "../keys", "org_id": "org-a"},
            lambda client: client.get_batch("../keys", org_id="org-a"),
        ),
        (
            "POST",
            b"/-/batches/..%2Freload%23/cancel",
            {"batch_id": "../reload#", "org_id": "org-a"},
            lambda client: client.cancel_batch("../reload#", org_id="org-a"),
        ),
    ],
    ids=["get", "cancel"],
)
def test_the_client_sends_a_batch_id_as_one_path_segment(
    monkeypatch, method, raw_path, params, call
):
    """Called directly, without the view's ID check, the client still sends the
    ID as one path segment: an unquoted ../ or # would reach another route."""
    sent = _record_gateway(monkeypatch, 200, {})

    call(GatewayClient("http://gateway.test", "admin-token"))

    (request,) = sent
    assert request.method == method
    # raw_path is the request target: the path as sent, then ?query.
    assert request.url.raw_path.split(b"?", 1)[0] == raw_path
    assert dict(request.url.params) == params

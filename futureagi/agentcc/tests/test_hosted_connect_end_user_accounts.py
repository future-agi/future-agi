"""Hosted connect for an app's own end users, slice 4: list and revoke.

The organization's backend (an org API key, like the slice 1 mint) lists the
end-user connections the organization holds and revokes them: one, or every
one of an ``external_user_id``. Each test is one property
(agentcc/docs/HOSTED-CONNECT-END-USERS.md, section 5). The vendor and the
gateway are fakes; nothing here reaches a network. A revoked credential is
asserted at the vault, the only place an end user's credential is read until
the gateway half (section 4) lands.
"""

import json
import uuid
from unittest.mock import patch

import pytest

from agentcc.models.hosted_connect import AgentccEndUser
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.mcp_revocation import Revocation
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CONSOLE,
    INTERNAL_SECRET,
    SERVER_ID,
    member,
    seed_config,
)
from agentcc.tests.test_hosted_connect_end_users import (
    PREVIEW_ENV,
    _key_client,
    _owner_org,
)

pytestmark = pytest.mark.django_db

LIST = "/agentcc/end-users/accounts/"
ONE = "/agentcc/end-users/accounts/{}/"
USER_ACCOUNTS = "/agentcc/end-users/{}/accounts/"
SECRET = "synthetic-upstream-access-token-9f3a"
REFRESH = "synthetic-upstream-refresh-token-4c1d"


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv(PREVIEW_ENV, "true")


@pytest.fixture(autouse=True)
def gateway():
    """The gateway purge and the upstream revoke, recorded."""
    with (
        patch.object(connect.gateway_credentials, "purge", return_value=True) as purge,
        patch.object(
            connect, "_revoke_upstream", return_value=Revocation("confirmed")
        ) as upstream,
    ):
        yield type("Fakes", (), {"purge": purge, "upstream": upstream})


@pytest.fixture
def config(organization, user):
    return seed_config(organization)


@pytest.fixture
def backend(organization, user, config):
    return _key_client(organization, user)


def _connected(org, external_user_id, server_id=SERVER_ID):
    end_user, _ = AgentccEndUser.objects.get_or_create(
        organization=org, external_user_id=external_user_id
    )
    return AgentccMCPCredential.objects.create(
        organization=org,
        server_id=server_id,
        scope="end_user",
        end_user=end_user,
        kind="oauth",
        status="active",
        encrypted_secret=encrypt_token(SECRET),
        encrypted_refresh=encrypt_token(REFRESH),
        oauth_issuer="https://issuer.example.test",
        oauth_client_id="client-1",
    )


def _status(credential):
    return AgentccMCPCredential.objects.get(pk=credential.pk).status


def _results(response):
    assert response.status_code == 200, response.content
    return response.json()["result"]["results"]


def test_the_list_names_each_connection_by_server_and_end_user(organization, backend):
    _connected(organization, "alice")
    _connected(organization, "bob")

    rows = _results(backend.get(LIST))

    assert sorted((r["external_user_id"], r["server_id"]) for r in rows) == [
        ("alice", SERVER_ID),
        ("bob", SERVER_ID),
    ]
    assert {r["status"] for r in rows} == {"active"}


def test_the_list_is_value_free(organization, backend):
    _connected(organization, "alice")

    response = backend.get(LIST)
    body = response.content.decode()

    assert SECRET not in body and REFRESH not in body
    (row,) = _results(response)
    assert set(row) == {
        "id",
        "external_user_id",
        "server_id",
        "status",
        "connected_at",
    }
    assert "encrypt" not in body


def test_the_list_filters_by_server_and_by_end_user(organization, backend):
    _connected(organization, "alice")
    _connected(organization, "alice", server_id="other-server")
    _connected(organization, "bob")

    by_server = _results(backend.get(LIST, {"server_id": "other-server"}))
    by_user = _results(backend.get(LIST, {"external_user_id": "bob"}))

    assert [(r["external_user_id"], r["server_id"]) for r in by_server] == [
        ("alice", "other-server")
    ]
    assert [r["external_user_id"] for r in by_user] == ["bob"]


def test_the_list_is_paged(organization, backend):
    for n in range(5):
        _connected(organization, f"user-{n}")

    first = backend.get(LIST, {"page_size": 2, "page": 1}).json()["result"]
    last = backend.get(LIST, {"page_size": 2, "page": 3}).json()["result"]

    assert first["count"] == 5
    assert len(first["results"]) == 2 and len(last["results"]) == 1


def test_the_list_never_shows_another_orgs_connections(organization, backend):
    other_org, _ = _owner_org()
    _connected(other_org, "mallory")
    _connected(organization, "alice")

    rows = _results(backend.get(LIST))

    assert [r["external_user_id"] for r in rows] == ["alice"]


def test_the_list_never_shows_a_persons_credential(organization, user, backend):
    AgentccMCPCredential.objects.create(
        organization=organization,
        server_id=SERVER_ID,
        scope="user",
        user=user,
        kind="oauth",
        status="active",
        encrypted_secret=encrypt_token(SECRET),
    )

    assert _results(backend.get(LIST)) == []


def test_a_connection_of_one_end_user_lists_through_its_own_path(organization, backend):
    _connected(organization, "alice")
    _connected(organization, "bob")

    rows = _results(backend.get(USER_ACCOUNTS.format("alice")))

    assert [r["external_user_id"] for r in rows] == ["alice"]


def test_revoking_one_connection_revokes_the_credential(organization, backend, gateway):
    mine = _connected(organization, "alice")
    other = _connected(organization, "bob")

    response = backend.delete(ONE.format(mine.pk))

    assert response.status_code == 200, response.content
    assert _status(mine) == "revoked"
    assert _status(other) == "active"


def test_a_revoke_is_pushed_to_the_gateway_under_the_end_user_slot(
    organization, backend, gateway
):
    mine = _connected(organization, "alice")

    backend.delete(ONE.format(mine.pk))

    gateway.purge.assert_called_once()
    args, kwargs = gateway.purge.call_args
    assert args[:2] == (str(organization.pk), SERVER_ID)
    assert kwargs.get("end_user_id") == "alice"
    assert gateway.upstream.call_count == 1


def test_a_revoked_credential_holds_no_active_grant_and_no_value(organization, backend):
    mine = _connected(organization, "alice")

    backend.delete(ONE.format(mine.pk))

    row = AgentccMCPCredential.objects.get(pk=mine.pk)
    assert not AgentccMCPCredential.objects.filter(
        organization=organization, scope="end_user", status="active"
    ).exists()
    assert row.encrypted_refresh is None
    assert row.gateway_purge_pending is False and row.oauth_revoke_pending is False


def test_a_failed_gateway_purge_stays_owed_and_a_repeat_retries_it(
    organization, backend, gateway
):
    mine = _connected(organization, "alice")
    gateway.purge.return_value = False

    first = backend.delete(ONE.format(mine.pk))

    assert first.status_code == 200
    assert first.json()["result"]["gateway_synced"] is False
    assert AgentccMCPCredential.objects.get(pk=mine.pk).gateway_purge_pending is True

    gateway.purge.return_value = True
    second = backend.delete(ONE.format(mine.pk))

    assert second.json()["result"]["gateway_synced"] is True
    assert AgentccMCPCredential.objects.get(pk=mine.pk).gateway_purge_pending is False


def test_revoking_twice_is_idempotent(organization, backend, gateway):
    mine = _connected(organization, "alice")

    first = backend.delete(ONE.format(mine.pk))
    second = backend.delete(ONE.format(mine.pk))

    assert first.status_code == second.status_code == 200
    assert _status(mine) == "revoked"
    assert gateway.upstream.call_count == 1  # the vendor is told once


def test_revoking_another_orgs_connection_is_404(organization, backend, gateway):
    other_org, _ = _owner_org()
    theirs = _connected(other_org, "mallory")

    response = backend.delete(ONE.format(theirs.pk))

    assert response.status_code == 404
    assert _status(theirs) == "active"
    gateway.purge.assert_not_called()


def test_revoking_an_unknown_connection_is_404(backend):
    assert backend.delete(ONE.format(uuid.uuid4())).status_code == 404


def test_revoking_a_persons_credential_through_this_route_is_404(
    organization, user, backend
):
    person = AgentccMCPCredential.objects.create(
        organization=organization,
        server_id=SERVER_ID,
        scope="user",
        user=user,
        kind="oauth",
        status="active",
        encrypted_secret=encrypt_token(SECRET),
    )

    assert backend.delete(ONE.format(person.pk)).status_code == 404
    assert _status(person) == "active"


def test_revoking_all_of_an_end_users_connections(organization, backend, gateway):
    a1 = _connected(organization, "alice")
    a2 = _connected(organization, "alice", server_id="other-server")
    bob = _connected(organization, "bob")

    response = backend.delete(USER_ACCOUNTS.format("alice"))

    assert response.status_code == 200, response.content
    assert response.json()["result"]["revoked"] == 2
    assert (_status(a1), _status(a2), _status(bob)) == ("revoked", "revoked", "active")
    assert gateway.purge.call_count == 2


def test_revoking_all_with_a_server_id_revokes_only_that_server(organization, backend):
    a1 = _connected(organization, "alice")
    a2 = _connected(organization, "alice", server_id="other-server")

    backend.delete(USER_ACCOUNTS.format("alice") + "?server_id=other-server")

    assert (_status(a1), _status(a2)) == ("active", "revoked")


def test_revoking_all_for_an_unknown_end_user_is_idempotent_zero(backend):
    response = backend.delete(USER_ACCOUNTS.format("nobody"))

    assert response.status_code == 200
    assert response.json()["result"]["revoked"] == 0


def test_revoking_all_never_touches_another_orgs_same_named_end_user(
    organization, backend
):
    other_org, _ = _owner_org()
    theirs = _connected(other_org, "alice")
    mine = _connected(organization, "alice")

    backend.delete(USER_ACCOUNTS.format("alice"))

    assert _status(mine) == "revoked"
    assert _status(theirs) == "active"


def test_a_reconnect_after_a_revoke_is_a_new_active_credential(organization, backend):
    first = _connected(organization, "alice")
    backend.delete(ONE.format(first.pk))

    second = _connected(organization, "alice")

    assert _status(first) == "revoked" and _status(second) == "active"


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.get(LIST),
        lambda c: c.get(USER_ACCOUNTS.format("alice")),
        lambda c: c.delete(USER_ACCOUNTS.format("alice")),
        lambda c: c.delete(ONE.format(uuid.uuid4())),
    ],
)
def test_a_browser_session_is_refused_even_for_an_owner(
    organization, auth_client, call
):
    assert call(auth_client).status_code == 403


def test_an_unauthenticated_call_is_refused(organization):
    from rest_framework.test import APIClient

    assert APIClient().get(LIST).status_code in (401, 403)


def test_a_members_key_is_refused(organization, workspace, config):
    person, _ = member(organization, workspace)
    client = _key_client(organization, person)

    assert client.get(LIST).status_code == 403
    assert client.delete(USER_ACCOUNTS.format("alice")).status_code == 403


def test_with_the_flag_off_the_routes_404_before_auth(organization, monkeypatch):
    from rest_framework.test import APIClient

    monkeypatch.setenv(PREVIEW_ENV, "false")
    anonymous = APIClient()

    assert anonymous.get(LIST).status_code == 404
    assert anonymous.delete(USER_ACCOUNTS.format("alice")).status_code == 404
    assert anonymous.delete(ONE.format(uuid.uuid4())).status_code == 404


def test_an_invalid_external_user_id_in_the_path_is_404(backend):
    assert backend.get(USER_ACCOUNTS.format("a b")).status_code == 404
    assert backend.delete(USER_ACCOUNTS.format("x" * 129)).status_code == 404


def test_a_revoke_leaves_no_secret_in_the_answer(organization, backend):
    mine = _connected(organization, "alice")

    body = backend.delete(ONE.format(mine.pk)).content.decode()

    assert SECRET not in body and REFRESH not in body
    assert json.loads(body)["result"]["revoked"] == 1

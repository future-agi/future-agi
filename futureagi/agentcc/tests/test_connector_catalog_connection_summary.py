"""The connected app's summary (gwc2197 REST connectors, drawer): who stored
its key and when, and the key's last four characters, on the server's card;
and the replacement of the key (with its region or host) on the same server,
after the add's own key check.

Fixtures are the catalog tests' own (bundle, probe, pushes, drift_free); the
gateway's probe is faked at its HTTP transport. Every value is synthetic.
"""

import json

import pytest
from django.urls import resolve

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.services import connector_catalog as catalog
from agentcc.services import mcp_credentials
from agentcc.tests import test_connector_catalog as _test_connector_catalog
from agentcc.tests import test_connector_catalog_part_values as _part_values
from agentcc.tests.test_connector_catalog import (  # noqa: F401 (helpers)
    SECRET,
    SECRET_2,
    _active,
    _add,
    _key,
    _member,
    _ok,
    _refused,
    _versions,
)

bundle = _test_connector_catalog.bundle
drift_free = _test_connector_catalog.drift_free
probe = _test_connector_catalog.probe
probe_budget = _test_connector_catalog.probe_budget
pushes = _test_connector_catalog.pushes
_customer_catalog = _part_values._customer_catalog

CATALOG = "/agentcc/connectors/catalog/"
ORBIT = "orbit-analytics"
ORBIT_VALUES = _part_values.ORBIT_VALUES
ORBIT_OTHER = _part_values.ORBIT_OTHER
NEW_KEY = "test-replaced-bearer-not-a-real-9f3a"
SHORT_KEY = "test-short"


def _server(client, app):
    return _ok(client.get(f"{CATALOG}{app}/"))["result"]["servers"][0]


def _added(client, value=SECRET_2, values=None):
    body = {
        "provider": "orbit-mcp",
        "part_values": ORBIT_VALUES if values is None else values,
        **_key(value),
    }
    return _ok(client.post(_add(ORBIT), body, format="json"), 201)


def _replace(client, value=NEW_KEY, values=None, app=ORBIT):
    body = {"credential": {"value": value}}
    if values is not None:
        body["part_values"] = values
    return client.put(_add(app), body, format="json")


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestConnectionSummary:
    def test_the_card_names_who_connected_it_when_and_the_key_ending(
        self, auth_client, user
    ):
        user.name = "Test Admin"
        user.save(update_fields=["name"])
        _added(auth_client)
        server = _server(auth_client, ORBIT)
        row = AgentccMCPCredential.objects.get(
            organization=user.organization, status="active"
        )
        assert server["connected"] is True
        assert server["connected_by"] == "Test Admin"
        assert server["connected_at"] == row.created_at.isoformat()
        assert server["key_hint"] == SECRET_2[-4:]
        assert len(server["key_hint"]) == 4
        assert server["part_values"] == ORBIT_VALUES

    def test_a_person_without_a_name_is_named_by_email(self, auth_client, user):
        user.name = ""
        user.save(update_fields=["name"])
        _added(auth_client)
        assert _server(auth_client, ORBIT)["connected_by"] == user.email

    def test_a_short_key_has_no_hint(self, auth_client, user):
        _added(auth_client, value=SHORT_KEY)
        server = _server(auth_client, ORBIT)
        assert "key_hint" not in server
        assert server["connected_by"]

    def test_no_secret_reaches_the_catalog_or_the_add(self, auth_client, user):
        added = _added(auth_client)
        detail = auth_client.get(f"{CATALOG}{ORBIT}/").content.decode()
        listing = auth_client.get(CATALOG).content.decode()
        for text in (json.dumps(added), detail, listing):
            assert SECRET_2 not in text
            assert SECRET_2[:-4] not in text
            assert SECRET_2[-9:] not in text

    def test_an_app_not_added_has_no_summary(self, auth_client):
        app = _ok(auth_client.get(f"{CATALOG}{ORBIT}/"))["result"]
        assert app["servers"] == []

    def test_the_hint_label_keeps_four_characters_only(self):
        secret = mcp_credentials.new_secret("api_key", NEW_KEY, "X-Test-Key")
        assert catalog.key_hint_label(secret) == f"Key ending {NEW_KEY[-4:]}"
        short = mcp_credentials.new_secret("api_key", SHORT_KEY, "X-Test-Key")
        assert catalog.key_hint_label(short) == ""
        assert catalog.key_hint_label(None) == ""


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestReplaceCredentials:
    def test_the_route_is_the_add_view(self):
        match = resolve(_add(ORBIT))
        assert match.func.view_class.__name__ == "ConnectorAddView"

    def test_the_new_key_is_checked_then_replaces_the_old_on_the_same_server(
        self, auth_client, user, probe, pushes
    ):
        org = user.organization
        _added(auth_client)
        old = AgentccMCPCredential.objects.get(organization=org, status="active")
        server_before = _active(org).mcp["servers"][ORBIT]
        vs_before = _active(org).mcp["virtual_servers"][ORBIT]
        probe.calls.clear()
        before = _versions(org)
        body = _ok(_replace(auth_client, values=ORBIT_OTHER))
        # The add's key check: one listing, with the new key and values.
        (call,) = probe.calls
        assert call["auth"]["value"] == NEW_KEY
        assert call["part_values"] == ORBIT_OTHER
        assert _versions(org) == before + 1
        server = _active(org).mcp["servers"][ORBIT]
        assert server["url"] == server_before["url"]
        assert server["catalog_ref"] == server_before["catalog_ref"]
        assert server["part_values"] == ORBIT_OTHER
        assert _active(org).mcp["virtual_servers"][ORBIT] == vs_before
        new = AgentccMCPCredential.objects.get(organization=org, status="active")
        old.refresh_from_db()
        assert old.status == "revoked" and new.pk != old.pk
        assert server["credential"]["credential_id"] == str(new.pk)
        result = body["result"]
        assert result["server_id"] == ORBIT and result["part_values"] == ORBIT_OTHER
        assert NEW_KEY not in json.dumps(body) and SECRET_2 not in json.dumps(body)
        card = _server(auth_client, ORBIT)
        assert card["key_hint"] == NEW_KEY[-4:]
        assert card["connected"] is True

    def test_the_stored_values_are_kept_when_none_are_sent(
        self, auth_client, user, probe
    ):
        _added(auth_client)
        probe.calls.clear()
        _ok(_replace(auth_client))
        assert probe.calls[0]["part_values"] == ORBIT_VALUES
        server = _active(user.organization).mcp["servers"][ORBIT]
        assert server["part_values"] == ORBIT_VALUES

    def test_a_refused_key_changes_nothing(self, auth_client, user, probe):
        org = user.organization
        _added(auth_client)
        old = AgentccMCPCredential.objects.get(organization=org, status="active")
        before = _versions(org)
        probe.answer = (200, {"ok": False, "latency_ms": 3, "error": "auth_required"})
        response = _replace(auth_client, values=ORBIT_OTHER)
        _refused(response, 400, "connector_credential_rejected")
        assert NEW_KEY not in response.content.decode()
        assert _versions(org) == before
        again = AgentccMCPCredential.objects.get(organization=org, status="active")
        assert again.pk == old.pk
        server = _active(org).mcp["servers"][ORBIT]
        assert server["part_values"] == ORBIT_VALUES

    def test_an_app_not_added_is_refused(self, auth_client):
        _refused(_replace(auth_client), 404, catalog.NOT_ADDED)

    def test_a_key_is_required(self, auth_client):
        _added(auth_client)
        response = auth_client.put(
            _add(ORBIT), {"part_values": ORBIT_OTHER}, format="json"
        )
        assert response.status_code == 400

    def test_only_an_org_admin_may_replace(self, auth_client, user, workspace):
        _added(auth_client)
        member_client, _ = _member(user.organization, workspace)
        assert _replace(member_client).status_code == 403


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestDisconnectedState:
    def test_a_disconnected_app_says_so_in_the_catalog(self, auth_client):
        assert (
            "disconnected" not in _ok(auth_client.get(f"{CATALOG}{ORBIT}/"))["result"]
        )
        _added(auth_client)
        _ok(auth_client.delete(_add(ORBIT)))
        app = _ok(auth_client.get(f"{CATALOG}{ORBIT}/"))["result"]
        assert app["disconnected"] is True and app["servers"] == []
        listed = {card["id"]: card for card in _ok(auth_client.get(CATALOG))["results"]}
        assert listed[ORBIT]["disconnected"] is True
        assert "disconnected" not in listed["acme-docs"]

    def test_connecting_again_clears_it(self, auth_client):
        _added(auth_client)
        _ok(auth_client.delete(_add(ORBIT)))
        _added(auth_client)
        app = _ok(auth_client.get(f"{CATALOG}{ORBIT}/"))["result"]
        assert "disconnected" not in app and app["connected"] is True

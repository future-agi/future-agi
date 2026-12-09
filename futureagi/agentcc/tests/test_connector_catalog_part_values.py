"""Customer-set key parts (gwc2197): a connector whose key comes with a
non-secret part each customer sets (an organization ID, a workspace slug).

A provider record declares such a part with ``source: customer`` and no value.
The org gives each one at add (``part_values``, beside url_variables); the
server keeps them as plain org config (``mcp.servers.<id>.part_values``,
never in the vault), the add-time listing probe sends them, and the gateway
fills the part from them. They can be changed only by the part-values edit,
which probes with the stored key and the new values first. A generic config
write can neither change them nor keep them across a change of URL. No value
reaches a log line, an error message or a refusal's body; a part's name may.

Fixtures are the catalog tests' own (bundle, probe, pushes, drift_free): the
bundle is written for each test with two apps whose keys come with customer
parts, and the gateway's probe is faked at its HTTP transport.
"""

import copy
import json
import logging
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework import serializers
from structlog.testing import capture_logs

from agentcc.contracts.gateway_admin import MCPProbeRequest, MCPServerOrgConfig
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers import org_config as org_config_rules
from agentcc.services import connector_catalog as catalog
from agentcc.services import connector_tool_listing, org_config_writer
from agentcc.services.gateway_admin import mcp_probe
from agentcc.tests import test_connector_catalog as _test_connector_catalog
from agentcc.tests.test_connector_catalog import (  # noqa: F401 (fixtures)
    SECRET_2,
    _active,
    _add,
    _app,
    _bundle,
    _key,
    _listed,
    _member,
    _ok,
    _probe_tool,
    _provider,
    _refused,
    _tool,
    _versions,
)

# Shared fixtures, bound by name so pytest finds them in this module.
bundle = _test_connector_catalog.bundle
drift_free = _test_connector_catalog.drift_free
probe = _test_connector_catalog.probe
probe_budget = _test_connector_catalog.probe_budget
pushes = _test_connector_catalog.pushes

CATALOG = "/agentcc/connectors/catalog/"
ORG_CONFIGS = "/agentcc/org-configs/"
UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"
UPDATE_SERVER = "/agentcc/gateways/default/update-mcp-server/"
REMOVE_SERVER = "/agentcc/gateways/default/remove-mcp-server/"

LOCKED = "connector_part_values_locked"
UNKNOWN = "connector_part_value_unknown"
MISSING = "connector_part_value_missing"
INVALID = "connector_part_value_invalid"

ORBIT_URL = "https://mcp.orbit-analytics.example.com/mcp"
ORBIT_REF = "orbit-analytics/orbit-mcp@1.0.0"
ORBIT_VALUES = {"x-orbit-org": "orbval-8d41c2"}
ORBIT_OTHER = {"x-orbit-org": "orbval-2b97e0"}
RIDGE_URL = "https://mcp.ridge-ci.example.com/mcp"
RIDGE_REF = "ridge-ci/ridge-mcp@1.0.0"
RIDGE_VALUES = {"x-ridge-prod-id": "prodval-1001", "x-ridge-dev-id": "devval-1002"}
ORBIT_PUT = "/agentcc/connectors/apps/orbit-analytics/part-values/"
ORBIT_VS = "vs_01JBCDEFGHJKMNPQRSTVWXYZ02"


def _put(app="orbit-analytics"):
    return f"/agentcc/connectors/apps/{app}/part-values/"


def _customer_bundle():
    """The catalog tests' bundle plus two apps whose key comes with customer
    parts: orbit-analytics (one, with its label, help and link) and ridge-ci
    (two). Both send the key as a bearer token."""
    data = _bundle()
    data["apps"] += [
        _app(
            "orbit-analytics",
            "Orbit Analytics",
            "Product analytics with an organization ID.",
            category="data",
            categories=["analytics"],
            default="orbit-mcp",
        ),
        _app(
            "ridge-ci",
            "Ridge CI",
            "Builds with a production and a development environment.",
            category="data",
            categories=["ci"],
            default="ridge-mcp",
        ),
    ]
    bearer = {
        "in": "header",
        "name": "Authorization",
        "prefix": "Bearer ",
        "secret": True,
        "label": "Access token",
    }
    data["providers"] += [
        _provider(
            "orbit-analytics",
            "orbit-mcp",
            auth={
                "kind": "api_key",
                "credentialParts": [
                    bearer,
                    {
                        "in": "header",
                        "name": "x-orbit-org",
                        "secret": False,
                        "source": "customer",
                        "label": "Organization ID",
                        "help": "Find it under Settings, General, ID.",
                        "helpUrl": "https://docs.orbit-analytics.example.com/org-id",
                    },
                ],
            },
            default_posture="auto",
            tools=[_tool("list_events")],
        ),
        _provider(
            "ridge-ci",
            "ridge-mcp",
            auth={
                "kind": "api_key",
                "credentialParts": [
                    bearer,
                    {
                        "in": "header",
                        "name": "x-ridge-prod-id",
                        "secret": False,
                        "source": "customer",
                        "label": "Production environment ID",
                        "help": "The numeric production environment ID.",
                    },
                    {
                        "in": "header",
                        "name": "x-ridge-dev-id",
                        "secret": False,
                        "source": "customer",
                        "label": "Development environment ID",
                        "help": "The numeric development environment ID.",
                    },
                ],
            },
            default_posture="auto",
            tools=[_tool("list_builds")],
        ),
    ]
    return data


@pytest.fixture(autouse=True)
def _customer_catalog(bundle, probe):
    bundle(_customer_bundle())
    probe.listings["mcp.orbit-analytics.example.com"] = [
        _probe_tool(_tool("list_events"))
    ]
    probe.listings["mcp.ridge-ci.example.com"] = [_probe_tool(_tool("list_builds"))]


def _orbit(values=None, **extra):
    return {
        "provider": "orbit-mcp",
        "part_values": ORBIT_VALUES if values is None else values,
        **_key(SECRET_2),
        **extra,
    }


def _added(auth_client, probe, pushes, app="orbit-analytics"):
    """Add a customer-parts connector, then clear what the add recorded."""
    body = (
        _orbit()
        if app == "orbit-analytics"
        else {
            "provider": "ridge-mcp",
            "part_values": RIDGE_VALUES,
            **_key(SECRET_2),
        }
    )
    _ok(auth_client.post(_add(app), body, format="json"), 201)
    probe.calls.clear()
    pushes.clear()


def _all_values(*groups):
    values = []
    for group in groups:
        values += list(group.values())
    return values


def _assert_no_value(values, *artifacts):
    text = "\n".join(
        a if isinstance(a, str) else json.dumps(a, default=str) for a in artifacts
    )
    for value in values:
        assert value not in text, value


# --- The card ------------------------------------------------------------------


class TestTheCard:
    def test_a_provider_with_customer_parts_is_listed_as_addable(self, auth_client):
        listed = _listed(auth_client)
        assert "orbit-analytics" in listed and "ridge-ci" in listed
        body = _ok(auth_client.get(CATALOG))
        for app in body["results"]:
            if app["id"] in ("orbit-analytics", "ridge-ci"):
                assert "status" not in app and app["providers"], app["id"]

    def test_the_credential_card_carries_the_customer_parts(self, auth_client):
        app = _ok(auth_client.get(f"{CATALOG}orbit-analytics/"))["result"]
        (provider,) = app["providers"]
        assert provider["credential"]["customer_parts"] == [
            {
                "in": "header",
                "name": "x-orbit-org",
                "label": "Organization ID",
                "help": "Find it under Settings, General, ID.",
                "help_url": "https://docs.orbit-analytics.example.com/org-id",
            }
        ]
        # The key's own card is as for any provider, and no part value is on it.
        assert provider["credential"]["kind"] == "bearer"
        assert provider["credential"]["name"] == "Authorization"

    def test_two_parts_are_listed_in_declared_order(self, auth_client):
        app = _ok(auth_client.get(f"{CATALOG}ridge-ci/"))["result"]
        parts = app["providers"][0]["credential"]["customer_parts"]
        assert [(p["in"], p["name"]) for p in parts] == [
            ("header", "x-ridge-prod-id"),
            ("header", "x-ridge-dev-id"),
        ]
        assert [p["label"] for p in parts] == [
            "Production environment ID",
            "Development environment ID",
        ]
        # help_url is a key of every part, empty when the record has none.
        assert all(set(p) == {"in", "name", "label", "help", "help_url"} for p in parts)

    def test_other_cards_have_no_customer_parts_key(self, auth_client):
        for app_id in ("acme-docs", "bolt-crm", "fern-files", "echo-chat"):
            app = _ok(auth_client.get(f"{CATALOG}{app_id}/"))["result"]
            for provider in app["providers"]:
                assert "customer_parts" not in provider["credential"], app_id
        body = _ok(auth_client.get(CATALOG))
        for app in body["results"]:
            if app["id"] in ("orbit-analytics", "ridge-ci"):
                continue
            for provider in app["providers"]:
                assert "customer_parts" not in provider["credential"], app["id"]

    def test_the_plan_exposes_the_customer_parts(self):
        plan = catalog.load_bundle().apps["orbit-analytics"].plans["orbit-mcp"]
        assert not isinstance(plan, catalog.Unavailable)
        assert plan.credential.card()["customer_parts"][0]["name"] == "x-orbit-org"
        other = catalog.load_bundle().apps["acme-docs"].plans["acme-mcp"]
        assert "customer_parts" not in other.credential.card()


# --- Add -----------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestAdd:
    def test_it_is_added_with_its_values_probed_and_stored_as_config(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        body = _ok(
            auth_client.post(_add("orbit-analytics"), _orbit(), format="json"), 201
        )
        result = body["result"]
        assert result["part_values"] == ORBIT_VALUES
        assert result["url"] == ORBIT_URL
        # One probe: the key as always, the values beside it, the record named
        # so the gateway fills the part from them.
        (call,) = probe.calls
        assert call["url"] == ORBIT_URL
        assert call["auth"] == {
            "type": "bearer",
            "header": "Authorization",
            "value": SECRET_2,
        }
        assert call["catalog_ref"] == ORBIT_REF
        assert call["part_values"] == ORBIT_VALUES
        assert _probe_request_errors(call) == []
        server = _active(org).mcp["servers"]["orbit-analytics"]
        assert server["part_values"] == ORBIT_VALUES
        assert server["catalog_ref"] == ORBIT_REF
        # The values are plain config: the vault holds only the key.
        (row,) = AgentccMCPCredential.objects.filter(
            organization=org, server_id="orbit-analytics"
        )
        for value in ORBIT_VALUES.values():
            assert value not in row.encrypted_secret
            assert value not in (row.header_name or "")
        assert AgentccMCPCredential.objects.filter(organization=org).count() == 1
        assert "part_values" not in json.dumps(server["credential"])

    def test_two_values_are_stored_and_probed_together(
        self, auth_client, user, pushes, probe
    ):
        body = _ok(
            auth_client.post(
                _add("ridge-ci"),
                {"provider": "ridge-mcp", "part_values": RIDGE_VALUES, **_key()},
                format="json",
            ),
            201,
        )
        assert body["result"]["part_values"] == RIDGE_VALUES
        (call,) = probe.calls
        assert call["part_values"] == RIDGE_VALUES and call["catalog_ref"] == RIDGE_REF
        server = _active(user.organization).mcp["servers"]["ridge-ci"]
        assert server["part_values"] == RIDGE_VALUES

    def test_the_default_provider_is_used_when_none_is_named(
        self, auth_client, user, pushes, probe
    ):
        _ok(
            auth_client.post(
                _add("orbit-analytics"),
                {"part_values": ORBIT_VALUES, **_key(SECRET_2)},
                format="json",
            ),
            201,
        )
        assert probe.calls[0]["part_values"] == ORBIT_VALUES

    def test_a_longest_value_is_taken(self, auth_client, user, pushes, probe):
        value = "a" * 253
        _ok(
            auth_client.post(
                _add("orbit-analytics"),
                _orbit({"x-orbit-org": value}),
                format="json",
            ),
            201,
        )
        assert probe.calls[0]["part_values"] == {"x-orbit-org": value}

    def test_a_provider_without_customer_parts_sends_no_part_values(
        self, auth_client, user, pushes, probe
    ):
        _ok(auth_client.post(_add("acme-docs"), _key(), format="json"), 201)
        (call,) = probe.calls
        assert "part_values" not in call
        server = _active(user.organization).mcp["servers"]["acme-docs"]
        assert "part_values" not in server

    @pytest.mark.parametrize(
        "extra, code, message",
        [
            (
                {"part_values": {}},
                MISSING,
                "part_values.x-orbit-org is required: Organization ID",
            ),
            (None, MISSING, "part_values.x-orbit-org is required: Organization ID"),
            (
                {
                    "part_values": {
                        "x-orbit-org": ORBIT_VALUES["x-orbit-org"],
                        "x-extra": "extra-5e90b7",
                    }
                },
                UNKNOWN,
                "part_values: x-extra is not a customer-set part of this provider",
            ),
            (
                {"part_values": {"Authorization": "forged-7a13c9"}},
                UNKNOWN,
                "part_values: Authorization is not a customer-set part of this provider",
            ),
            (
                {"part_values": {"x-orbit-org": "has space 4f2a"}},
                INVALID,
                "x-orbit-org",
            ),
            (
                {"part_values": {"x-orbit-org": "line\r\nX-Evil: 4f2a"}},
                INVALID,
                "x-orbit-org",
            ),
            (
                {"part_values": {"x-orbit-org": "café-4f2a"}},
                INVALID,
                "x-orbit-org",
            ),
            (
                {"part_values": {"x-orbit-org": "a" * 254}},
                INVALID,
                "x-orbit-org",
            ),
        ],
        ids=[
            "empty",
            "absent",
            "unknown-name",
            "secret-part-name",
            "space",
            "control-characters",
            "not-ascii",
            "too-long",
        ],
    )
    def test_a_refused_add_names_the_part_and_changes_nothing(
        self, auth_client, user, pushes, probe, extra, code, message, caplog
    ):
        org = user.organization
        body = _orbit()
        if extra is None:
            del body["part_values"]
        else:
            body.update(extra)
        given = list((extra or {}).get("part_values", {}).values())
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            response = auth_client.post(_add("orbit-analytics"), body, format="json")
        refused = _refused(response, 400, code)
        assert message in json.dumps(refused)
        _assert_no_value(
            given + ["4f2a", "5e90b7", "7a13c9"], refused, logs, caplog.text
        )
        assert probe.calls == [] and pushes == []
        assert _versions(org) == 0
        assert not AgentccMCPCredential.objects.filter(organization=org).exists()

    def test_one_of_two_parts_left_out_names_that_part(
        self, auth_client, user, pushes, probe
    ):
        refused = _refused(
            auth_client.post(
                _add("ridge-ci"),
                {
                    "provider": "ridge-mcp",
                    "part_values": {"x-ridge-prod-id": RIDGE_VALUES["x-ridge-prod-id"]},
                    **_key(),
                },
                format="json",
            ),
            400,
            MISSING,
        )
        text = json.dumps(refused)
        assert (
            "part_values.x-ridge-dev-id is required: Development environment ID" in text
        )
        assert RIDGE_VALUES["x-ridge-prod-id"] not in text
        assert probe.calls == [] and pushes == []

    def test_a_provider_without_customer_parts_takes_no_part_values(
        self, auth_client, user, pushes, probe
    ):
        refused = _refused(
            auth_client.post(
                _add("acme-docs"),
                {"part_values": {"x-acme-org": "acmeval-61d0"}, **_key()},
                format="json",
            ),
            400,
            UNKNOWN,
        )
        assert "acmeval-61d0" not in json.dumps(refused)
        assert probe.calls == [] and pushes == [] and _versions(user.organization) == 0

    def test_a_non_admin_cannot_add_with_values(
        self, auth_client, user, workspace, pushes, probe
    ):
        client, _ = _member(user.organization, workspace)
        assert (
            client.post(_add("orbit-analytics"), _orbit(), format="json").status_code
            == 403
        )
        assert probe.calls == [] and pushes == []

    def test_a_listing_the_provider_refuses_stores_nothing(
        self, auth_client, user, pushes, probe
    ):
        probe.answer = (200, {"ok": False, "latency_ms": 3, "error": "auth_required"})
        body = _refused(
            auth_client.post(_add("orbit-analytics"), _orbit(), format="json"),
            400,
            "connector_credential_rejected",
        )
        _assert_no_value(_all_values(ORBIT_VALUES) + [SECRET_2], body)
        assert len(probe.calls) == 1 and pushes == []
        assert _versions(user.organization) == 0


def _probe_request_errors(call):
    try:
        MCPProbeRequest.model_validate(call)
    except Exception as e:  # noqa: BLE001
        return [str(type(e).__name__)]
    return []


# --- The probe -----------------------------------------------------------------


class TestTheProbeSendsThePartValues:
    def test_mcp_probe_puts_them_in_the_body(self, probe):
        mcp_probe.probe(
            "org-1",
            ORBIT_URL,
            transport="http",
            auth={"type": "bearer", "value": SECRET_2},
            catalog_ref=ORBIT_REF,
            part_values=ORBIT_VALUES,
        )
        (call,) = probe.calls
        assert call["part_values"] == ORBIT_VALUES
        assert call["catalog_ref"] == ORBIT_REF
        assert MCPProbeRequest.model_validate(call).model_dump().get("part_values") == (
            ORBIT_VALUES
        )

    @pytest.mark.parametrize("empty", [None, {}])
    def test_mcp_probe_sends_none_when_there_are_none(self, probe, empty):
        mcp_probe.probe("org-1", ORBIT_URL, part_values=empty)
        (call,) = probe.calls
        assert "part_values" not in call

    def test_list_tools_passes_them_on(self, probe):
        listing = connector_tool_listing.list_tools(
            "org-1",
            ORBIT_URL,
            transport="http",
            auth={"type": "bearer", "value": SECRET_2},
            catalog_ref=ORBIT_REF,
            part_values=ORBIT_VALUES,
        )
        assert [tool.name for tool in listing.tools] == ["list_events"]
        (call,) = probe.calls
        assert call["part_values"] == ORBIT_VALUES

    def test_list_tools_sends_none_when_there_are_none(self, probe):
        connector_tool_listing.list_tools(
            "org-1", ORBIT_URL, transport="http", auth=None, catalog_ref=ORBIT_REF
        )
        assert "part_values" not in probe.calls[0]

    def test_list_tools_hands_them_to_the_probe_by_name(self):
        with patch.object(mcp_probe, "probe") as fake:
            fake.side_effect = RuntimeError("stop")
            with pytest.raises(RuntimeError):
                connector_tool_listing.list_tools(
                    "org-1",
                    ORBIT_URL,
                    transport="http",
                    auth=None,
                    catalog_ref=ORBIT_REF,
                    part_values=ORBIT_VALUES,
                )
        assert fake.call_args.kwargs["part_values"] == ORBIT_VALUES


# --- The service's own signatures ----------------------------------------------


@pytest.mark.django_db
class TestTheService:
    def test_add_connector_takes_part_values(self, user, pushes, probe):
        result = catalog.add_connector(
            user.organization,
            "orbit-analytics",
            provider_id="orbit-mcp",
            mode="agent",
            url_variables={},
            actor=user,
            credential=SECRET_2,
            part_values=ORBIT_VALUES,
        )
        assert result["part_values"] == ORBIT_VALUES

    @pytest.mark.parametrize(
        "values, code",
        [
            ({"x-orbit-org": "orbval-1", "x-extra": "extra-1"}, UNKNOWN),
            ({}, MISSING),
            (None, MISSING),
            ({"x-orbit-org": "bad value"}, INVALID),
        ],
    )
    def test_add_connector_refuses_with_the_codes(
        self, user, pushes, probe, values, code
    ):
        with pytest.raises(catalog.ConnectorInvalid) as refused:
            catalog.add_connector(
                user.organization,
                "orbit-analytics",
                provider_id="orbit-mcp",
                mode="agent",
                url_variables={},
                actor=user,
                credential=SECRET_2,
                part_values=values,
            )
        assert refused.value.code == code
        assert "bad value" not in str(refused.value)
        assert "orbval-1" not in str(refused.value) and "extra-1" not in str(
            refused.value
        )

    def test_edit_part_values_is_a_service(self, user, pushes, probe, auth_client):
        _added(auth_client, probe, pushes)
        catalog.edit_part_values(
            user.organization,
            "orbit-analytics",
            part_values=ORBIT_OTHER,
            actor=user,
        )
        server = _active(user.organization).mcp["servers"]["orbit-analytics"]
        assert server["part_values"] == ORBIT_OTHER

    def test_edit_part_values_of_an_app_not_added(self, user, pushes, probe):
        with pytest.raises(catalog.ConnectorNotFound) as refused:
            catalog.edit_part_values(
                user.organization,
                "orbit-analytics",
                part_values=ORBIT_OTHER,
                actor=user,
            )
        assert refused.value.code == catalog.NOT_ADDED


# --- Edit ----------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestEdit:
    def test_the_route_is_the_part_values_view(self):
        match = resolve(ORBIT_PUT)
        assert match.func.view_class.__name__ == "ConnectorPartValuesView"
        assert match.kwargs == {"app_id": "orbit-analytics"}

    def test_the_new_values_are_probed_once_then_written(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        before = _versions(org)
        old = _active(org).mcp["servers"]["orbit-analytics"]
        _ok(auth_client.put(ORBIT_PUT, {"part_values": ORBIT_OTHER}, format="json"))
        # One probe, with the stored key and the new values.
        (call,) = probe.calls
        assert call["url"] == ORBIT_URL
        assert call["auth"]["value"] == SECRET_2
        assert call["catalog_ref"] == ORBIT_REF
        assert call["part_values"] == ORBIT_OTHER
        # One new config version holds them; nothing else of the server moved.
        assert _versions(org) == before + 1
        server = _active(org).mcp["servers"]["orbit-analytics"]
        assert server["part_values"] == ORBIT_OTHER
        assert {k: v for k, v in server.items() if k != "part_values"} == {
            k: v for k, v in old.items() if k != "part_values"
        }
        assert AgentccMCPCredential.objects.filter(organization=org).count() == 1
        assert pushes, "the new config is pushed to the gateway"

    def test_two_parts_are_replaced_together(self, auth_client, user, pushes, probe):
        _added(auth_client, probe, pushes, "ridge-ci")
        new = {"x-ridge-prod-id": "prodval-2001", "x-ridge-dev-id": "devval-2002"}
        _ok(auth_client.put(_put("ridge-ci"), {"part_values": new}, format="json"))
        assert probe.calls[0]["part_values"] == new
        server = _active(user.organization).mcp["servers"]["ridge-ci"]
        assert server["part_values"] == new

    @pytest.mark.parametrize(
        "answer, status, code",
        [
            (
                {"ok": False, "latency_ms": 3, "error": "auth_required"},
                400,
                "connector_credential_rejected",
            ),
            (
                {"ok": False, "latency_ms": 3, "error": "egress_refused"},
                502,
                "connector_tool_listing_failed",
            ),
        ],
    )
    def test_a_probe_that_fails_leaves_the_config_as_it_was(
        self, auth_client, user, pushes, probe, answer, status, code, caplog
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        before, config = _versions(org), _active(org)
        probe.answer = (200, answer)
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            response = auth_client.put(
                ORBIT_PUT, {"part_values": ORBIT_OTHER}, format="json"
            )
        body = _refused(response, status, code)
        _assert_no_value(_all_values(ORBIT_OTHER) + [SECRET_2], body, logs, caplog.text)
        assert len(probe.calls) == 1
        assert _versions(org) == before and _active(org).pk == config.pk
        assert _active(org).mcp["servers"]["orbit-analytics"]["part_values"] == (
            ORBIT_VALUES
        )
        assert pushes == []

    @pytest.mark.parametrize(
        "values, code",
        [
            ({}, MISSING),
            ({"x-orbit-org": "orbval-2b97e0", "x-extra": "extra-5e90b7"}, UNKNOWN),
            ({"Authorization": "forged-7a13c9"}, UNKNOWN),
            ({"x-orbit-org": "has space 4f2a"}, INVALID),
            ({"x-orbit-org": "a" * 254}, INVALID),
        ],
        ids=["empty", "unknown", "secret-part", "space", "too-long"],
    )
    def test_it_is_validated_as_the_add_is(
        self, auth_client, user, pushes, probe, values, code, caplog
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        before = _versions(org)
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            response = auth_client.put(
                ORBIT_PUT, {"part_values": values}, format="json"
            )
        body = _refused(response, 400, code)
        _assert_no_value(
            _all_values(values) + ["4f2a", "5e90b7", "7a13c9"], body, logs, caplog.text
        )
        assert "x-orbit-org" in json.dumps(body) or code == UNKNOWN
        assert probe.calls == [] and pushes == []
        assert _versions(org) == before
        assert _active(org).mcp["servers"]["orbit-analytics"]["part_values"] == (
            ORBIT_VALUES
        )

    def test_the_messages_are_the_adds(self, auth_client, user, pushes, probe):
        _added(auth_client, probe, pushes)
        missing = _refused(
            auth_client.put(ORBIT_PUT, {"part_values": {}}, format="json"), 400, MISSING
        )
        assert "part_values.x-orbit-org is required: Organization ID" in json.dumps(
            missing
        )
        unknown = _refused(
            auth_client.put(
                ORBIT_PUT,
                {"part_values": {**ORBIT_OTHER, "x-extra": "extra-5e90b7"}},
                format="json",
            ),
            400,
            UNKNOWN,
        )
        assert (
            "part_values: x-extra is not a customer-set part of this provider"
            in json.dumps(unknown)
        )

    def test_an_app_that_is_not_added_is_refused(
        self, auth_client, user, pushes, probe
    ):
        _refused(
            auth_client.put(ORBIT_PUT, {"part_values": ORBIT_OTHER}, format="json"),
            404,
            "connector_not_added",
        )
        assert probe.calls == [] and pushes == []
        assert _versions(user.organization) == 0

    def test_a_connector_without_customer_parts_takes_none(
        self, auth_client, user, pushes, probe
    ):
        _ok(auth_client.post(_add("acme-docs"), _key(), format="json"), 201)
        probe.calls.clear()
        before = _versions(user.organization)
        _refused(
            auth_client.put(
                _put("acme-docs"), {"part_values": {"x-acme-org": "v-1"}}, format="json"
            ),
            400,
            UNKNOWN,
        )
        assert probe.calls == [] and _versions(user.organization) == before

    def test_only_an_org_admin_may_edit(
        self, auth_client, user, workspace, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        client, _ = _member(org, workspace)
        before = _versions(org)
        response = client.put(ORBIT_PUT, {"part_values": ORBIT_OTHER}, format="json")
        assert response.status_code == 403, response.json()
        assert probe.calls == [] and pushes == [] and _versions(org) == before
        assert _active(org).mcp["servers"]["orbit-analytics"]["part_values"] == (
            ORBIT_VALUES
        )

    def test_get_and_post_are_not_allowed(self, auth_client):
        assert auth_client.get(ORBIT_PUT).status_code == 405
        assert auth_client.post(ORBIT_PUT, {}, format="json").status_code == 405

    def test_the_stored_key_is_never_changed_or_returned(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        row = AgentccMCPCredential.objects.get(organization=org, status="active")
        response = auth_client.put(
            ORBIT_PUT, {"part_values": ORBIT_OTHER}, format="json"
        )
        assert SECRET_2 not in response.content.decode()
        again = AgentccMCPCredential.objects.get(organization=org, status="active")
        assert again.pk == row.pk and again.encrypted_secret == row.encrypted_secret


# --- Logs ----------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestNoLogHoldsAValue:
    def test_add_and_edit_log_no_value(self, auth_client, user, pushes, probe, caplog):
        values = ORBIT_VALUES.values()
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            _ok(auth_client.post(_add("orbit-analytics"), _orbit(), format="json"), 201)
            _ok(auth_client.put(ORBIT_PUT, {"part_values": ORBIT_OTHER}, format="json"))
        assert logs, "the add and the edit log"
        _assert_no_value(
            list(values) + list(ORBIT_OTHER.values()) + [SECRET_2], logs, caplog.text
        )

    def test_a_failed_edit_and_the_refusals_log_no_value(
        self, auth_client, user, pushes, probe, caplog
    ):
        _added(auth_client, probe, pushes)
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            probe.answer = (
                200,
                {"ok": False, "latency_ms": 3, "error": "auth_required"},
            )
            auth_client.put(ORBIT_PUT, {"part_values": ORBIT_OTHER}, format="json")
            auth_client.put(
                ORBIT_PUT,
                {"part_values": {"x-orbit-org": "bad space 9c3e1"}},
                format="json",
            )
            auth_client.post(
                _add("ridge-ci"),
                {"part_values": {"x-ridge-prod-id": "bad space 9c3e1"}, **_key()},
                format="json",
            )
        _assert_no_value(
            list(ORBIT_OTHER.values()) + ["9c3e1", SECRET_2], logs, caplog.text
        )


# --- The generic config write cannot change them -------------------------------


def _stored_mcp():
    return {
        "enabled": True,
        "servers": {
            "orbit-analytics": {
                "url": ORBIT_URL,
                "transport": "http",
                "catalog_ref": ORBIT_REF,
                "part_values": dict(ORBIT_VALUES),
            },
            "ridge-ci": {
                "url": RIDGE_URL,
                "transport": "http",
                "catalog_ref": RIDGE_REF,
            },
            "wiki": {"url": "https://wiki.example.com/mcp", "transport": "http"},
        },
        "virtual_servers": {
            "orbit-analytics": {
                "id": ORBIT_VS,
                "title": "Orbit Analytics",
                "members": ["orbit-analytics"],
            }
        },
    }


def _seed_config(organization, mcp=None, *, version=1, is_active=True):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=is_active,
        mcp=_stored_mcp() if mcp is None else mcp,
    )


def _change(mcp):
    mcp["servers"]["orbit-analytics"]["part_values"] = {"x-orbit-org": "forged-0aa1"}


def _add_key(mcp):
    mcp["servers"]["orbit-analytics"]["part_values"]["x-extra"] = "forged-0aa1"


def _drop(mcp):
    del mcp["servers"]["orbit-analytics"]["part_values"]


def _empty(mcp):
    mcp["servers"]["orbit-analytics"]["part_values"] = {}


def _give(mcp):
    mcp["servers"]["ridge-ci"]["part_values"] = {"x-ridge-prod-id": "forged-0aa1"}


SHAPES = {
    "changed": (_change, "orbit-analytics"),
    "added-key": (_add_key, "orbit-analytics"),
    "dropped": (_drop, "orbit-analytics"),
    "emptied": (_empty, "orbit-analytics"),
    "given-to-a-connector-without": (_give, "ridge-ci"),
}


def _shaped(edit):
    mcp = _stored_mcp()
    edit(mcp)
    return mcp


@pytest.fixture
def gateway_pushes():
    with (
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ) as saved,
        patch("agentcc.views.gateway.push_org_config", return_value=True) as gateway,
    ):
        yield saved, gateway


def _assert_locked(response, server, organization, stored, pushes):
    body = response.json()
    assert response.status_code == 400, body
    assert (body["code"], body.get("param")) == (
        LOCKED,
        f"mcp.servers.{server}.part_values",
    )
    assert "forged-0aa1" not in json.dumps(body)
    assert _versions(organization) == 1
    assert _active(organization).pk == stored.pk
    assert _active(organization).mcp == stored.mcp
    assert not any(push.called for push in pushes)


@pytest.mark.integration
@pytest.mark.api
class TestAnOrgWriteCannotChangeThem:
    @pytest.mark.parametrize("name", SHAPES)
    def test_post_org_configs(self, auth_client, organization, gateway_pushes, name):
        edit, server = SHAPES[name]
        stored = _seed_config(organization)
        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")
        _assert_locked(response, server, organization, stored, gateway_pushes)

    @pytest.mark.parametrize("name", SHAPES)
    def test_update_config(self, auth_client, organization, gateway_pushes, name):
        edit, server = SHAPES[name]
        stored = _seed_config(organization)
        response = auth_client.post(
            UPDATE_CONFIG, {"mcp": _shaped(edit)}, format="json"
        )
        if name in ("dropped", "emptied"):
            # update-config deep-merges its section into the active one, so it
            # cannot drop or empty a key: the stored values stay as they were.
            assert response.status_code == 200, response.json()
            kept = _active(organization).mcp["servers"][server]["part_values"]
            assert kept == stored.mcp["servers"][server]["part_values"]
            return
        _assert_locked(response, server, organization, stored, gateway_pushes)

    @pytest.mark.parametrize("name", SHAPES)
    def test_update_mcp_server(self, auth_client, organization, gateway_pushes, name):
        edit, server = SHAPES[name]
        stored = _seed_config(organization)
        entry = _shaped(edit)["servers"][server]
        response = auth_client.post(
            UPDATE_SERVER, {"server_id": server, "config": entry}, format="json"
        )
        _assert_locked(response, server, organization, stored, gateway_pushes)

    @pytest.mark.parametrize("name", SHAPES)
    def test_activating_an_older_version_that_differs(
        self, auth_client, organization, gateway_pushes, name
    ):
        edit, server = SHAPES[name]
        stored = _seed_config(organization)
        version = _seed_config(organization, _shaped(edit), version=2, is_active=False)
        response = auth_client.post(
            f"{ORG_CONFIGS}{version.pk}/activate/", {}, format="json"
        )
        body = response.json()
        assert response.status_code == 400, body
        assert (body["code"], body.get("param")) == (
            LOCKED,
            f"mcp.servers.{server}.part_values",
        )
        assert _active(organization).pk == stored.pk
        version.refresh_from_db()
        assert not version.is_active
        assert not any(push.called for push in gateway_pushes)

    @pytest.mark.parametrize("name", SHAPES)
    def test_enforce_mcp_write_refuses_it(self, name):
        edit, server = SHAPES[name]
        with pytest.raises(serializers.ValidationError) as refused:
            org_config_rules.enforce_mcp_write(_shaped(edit), _stored_mcp())
        assert getattr(refused.value, "param", None) == (
            f"mcp.servers.{server}.part_values"
        )
        assert LOCKED in str(refused.value.get_codes())

    def test_refuse_connector_changes_names_the_param(self):
        with pytest.raises(org_config_rules.ConnectorConfigRefused) as refused:
            org_config_rules.refuse_connector_changes(_shaped(_change), _stored_mcp())
        assert refused.value.param == "mcp.servers.orbit-analytics.part_values"

    def test_a_save_that_leaves_them_alone_passes(
        self, auth_client, organization, gateway_pushes
    ):
        _seed_config(organization)

        def edit(mcp):
            mcp["servers"]["orbit-analytics"]["timeout_ms"] = 5000

        response = auth_client.post(ORG_CONFIGS, {"mcp": _shaped(edit)}, format="json")
        assert response.status_code == 200, response.json()
        saved = _active(organization).mcp["servers"]["orbit-analytics"]
        assert saved["part_values"] == ORBIT_VALUES and saved["timeout_ms"] == 5000

    def test_a_server_that_is_no_connector_is_not_held(self):
        # No catalog_ref, so the rule has nothing to hold.
        stored = _stored_mcp()
        value = copy.deepcopy(stored)
        value["servers"]["wiki"]["timeout_ms"] = 5000
        org_config_rules.refuse_connector_changes(value, stored)

    def test_remove_still_deletes_a_connector_with_values(
        self, auth_client, organization, gateway_pushes
    ):
        _seed_config(organization)
        response = auth_client.post(
            REMOVE_SERVER, {"server_id": "orbit-analytics"}, format="json"
        )
        assert response.status_code == 200, response.json()
        assert "orbit-analytics" not in _active(organization).mcp["servers"]

    def test_the_catalog_add_and_edit_still_may(self, auth_client, user, pushes, probe):
        _added(auth_client, probe, pushes)
        _ok(auth_client.put(ORBIT_PUT, {"part_values": ORBIT_OTHER}, format="json"))
        assert (
            _active(user.organization).mcp["servers"]["orbit-analytics"]["part_values"]
            == ORBIT_OTHER
        )


# --- A change of URL resets them -----------------------------------------------


class TestAChangeOfURLResetsThem:
    NEW_URL = "https://mcp.orbit-analytics.example.com/v2/mcp"

    def _write(self, organization, edit):
        def updater(config):
            mcp = copy.deepcopy(config.mcp)
            edit(mcp)
            config.mcp = mcp

        return org_config_writer.write_config_version_with(
            organization, updater, push=lambda _: True
        )

    def test_the_written_config_has_none_after_the_url_changes(self, organization):
        _seed_config(organization)

        def edit(mcp):
            mcp["servers"]["orbit-analytics"]["url"] = self.NEW_URL

        self._write(organization, edit)
        server = _active(organization).mcp["servers"]["orbit-analytics"]
        assert server["url"] == self.NEW_URL
        assert "part_values" not in server
        assert server["catalog_ref"] == ORBIT_REF
        assert _versions(organization) == 2

    def test_enforce_mcp_write_removes_them_from_the_value(self):
        stored = _stored_mcp()
        value = copy.deepcopy(stored)
        value["servers"]["orbit-analytics"]["url"] = self.NEW_URL
        out = org_config_rules.enforce_mcp_write(value, stored)
        server = out["servers"]["orbit-analytics"]
        assert server["url"] == self.NEW_URL and "part_values" not in server

    def test_an_unchanged_url_keeps_them(self, organization):
        _seed_config(organization)

        def edit(mcp):
            mcp["servers"]["orbit-analytics"]["timeout_ms"] = 5000

        self._write(organization, edit)
        server = _active(organization).mcp["servers"]["orbit-analytics"]
        assert server["part_values"] == ORBIT_VALUES

    def test_only_that_servers_are_reset(self, organization):
        mcp = _stored_mcp()
        mcp["servers"]["ridge-ci"]["part_values"] = dict(RIDGE_VALUES)
        _seed_config(organization, mcp)

        def edit(mcp):
            mcp["servers"]["orbit-analytics"]["url"] = self.NEW_URL
            mcp["servers"]["wiki"]["url"] = "https://wiki.example.com/v2/mcp"

        self._write(organization, edit)
        servers = _active(organization).mcp["servers"]
        assert "part_values" not in servers["orbit-analytics"]
        assert servers["ridge-ci"]["part_values"] == RIDGE_VALUES

    def test_a_url_change_through_update_mcp_server_resets_them(
        self, auth_client, organization, gateway_pushes
    ):
        _seed_config(organization)
        entry = _stored_mcp()["servers"]["orbit-analytics"]
        entry["url"] = self.NEW_URL
        response = auth_client.post(
            UPDATE_SERVER,
            {"server_id": "orbit-analytics", "config": entry},
            format="json",
        )
        server = _active(organization).mcp["servers"]["orbit-analytics"]
        assert response.status_code == 200, response.json()
        assert server["url"] == self.NEW_URL and "part_values" not in server


# --- What org_config accepts ---------------------------------------------------


class TestOrgConfigValidation:
    PATH = "mcp.servers.orbit-analytics"

    def _entry(self, part_values, **extra):
        return {
            "url": ORBIT_URL,
            "transport": "http",
            "catalog_ref": ORBIT_REF,
            "part_values": part_values,
            **extra,
        }

    def test_the_contract_and_the_keys_know_the_field(self):
        assert "part_values" in MCPServerOrgConfig.model_fields
        assert "part_values" in org_config_rules._V2_MCP_SERVER_KEYS

    @pytest.mark.parametrize(
        "part_values",
        [
            {"x-orbit-org": "orbval-8d41c2"},
            {"X-Org_1.a~b": "v"},
            {"a": "a" * 253},
            {f"p{i}": "v" for i in range(8)},
            {"!#$%&'*+.^_`|~0-9A-Za-z-": "v"},
        ],
    )
    def test_a_good_object_passes(self, part_values):
        org_config_rules._validate_catalog_record(self.PATH, self._entry(part_values))

    @pytest.mark.parametrize(
        "part_values",
        [
            {f"p{i}": "v" for i in range(9)},
            {"bad name": "v"},
            {"": "v"},
            {"a" * 65: "v"},
            {"x(y)": "v"},
            {"x-orbit-org": ""},
            {"x-orbit-org": "has space"},
            {"x-orbit-org": "a" * 254},
            {"x-orbit-org": "café"},
            {"x-orbit-org": "line\nbreak"},
            {"x-orbit-org": 7},
            {"x-orbit-org": None},
            ["x-orbit-org"],
            "x-orbit-org",
        ],
        ids=[
            "nine-entries",
            "name-space",
            "name-empty",
            "name-too-long",
            "name-separator",
            "value-empty",
            "value-space",
            "value-too-long",
            "value-not-ascii",
            "value-newline",
            "value-number",
            "value-null",
            "a-list",
            "a-string",
        ],
    )
    def test_a_bad_value_is_refused_naming_part_values(self, part_values):
        with pytest.raises(serializers.ValidationError) as refused:
            org_config_rules._validate_catalog_record(
                self.PATH, self._entry(part_values)
            )
        text = json.dumps(refused.value.detail, default=str)
        assert "part_values" in text
        for leaked in ("has space", "line\\nbreak", "caf"):
            assert leaked not in text

    def test_part_values_without_a_catalog_ref_are_refused(self):
        entry = {"url": ORBIT_URL, "transport": "http", "part_values": ORBIT_VALUES}
        with pytest.raises(serializers.ValidationError) as refused:
            org_config_rules._validate_catalog_record(self.PATH, entry)
        assert "part_values" in json.dumps(refused.value.detail, default=str)
        assert "orbval-8d41c2" not in json.dumps(refused.value.detail, default=str)

    def test_a_server_with_no_part_values_passes_as_before(self):
        org_config_rules._validate_catalog_record(
            self.PATH, {"url": ORBIT_URL, "transport": "http"}
        )
        org_config_rules._validate_catalog_record(
            self.PATH,
            {"url": ORBIT_URL, "transport": "http", "catalog_ref": ORBIT_REF},
        )

    def test_a_write_with_part_values_on_a_plain_server_is_refused(
        self, auth_client, organization
    ):
        _seed_config(organization)
        mcp = _stored_mcp()
        mcp["servers"]["wiki"]["part_values"] = {"x-a": "v-1"}
        with patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ):
            response = auth_client.post(ORG_CONFIGS, {"mcp": mcp}, format="json")
        assert response.status_code == 400, response.json()
        assert "v-1" not in json.dumps(response.json())
        assert _versions(organization) == 1

"""Host selectors (gwc2197, fi-security ruling): a customer-set key part that
is the customer's own host at the vendor's cloud (a Weaviate cluster URL, a
Saleor API URL).

A provider record declares one with ``source: customer``,
``kind: host_selector``, ``hosts: [<vendor domain>, ...]`` and optional
``ports``. The value is held to the customer-part value rule (1-253 printable
ASCII, no space) and then to the selector rule, the same in Go
(credtemplate) and Python (mcp_credential_placement): lower-case ``https://``,
no ``? # \\ % @``, no IPv6, a port only when listed, a host that is a listed
domain or a subdomain of one, never an IP literal, a plain path. A refusal
names the part and the rule, never the value.

An edit that changes a host selector's value takes the credential
permission, detaches the stored key (needs_reauth, so the key is entered
again for the new host), and writes an audit event, all in one config
version. An edit of an ID or slug part only keeps the earlier rule.

Fixtures are the catalog tests' own, with a bundle of four apps written for
each test; the gateway's probe is faked at its HTTP transport.
"""

import copy
import json
import logging
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from accounts.models.audit_log import AuditLog
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.services import connector_catalog as catalog
from agentcc.tests import test_connector_catalog as _test_connector_catalog
from agentcc.tests import test_connector_catalog_part_values as _test_part_values
from agentcc.tests.test_connector_catalog import (  # noqa: F401 (fixtures)
    SECRET,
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
gateway_pushes = _test_part_values.gateway_pushes

CATALOG = "/agentcc/connectors/catalog/"
ORG_CONFIGS = "/agentcc/org-configs/"
UPDATE_SERVER = "/agentcc/gateways/default/update-mcp-server/"

HOST_REFUSED = "connector_part_value_host_refused"
INVALID = "connector_part_value_invalid"
MISSING = "connector_part_value_missing"
LOCKED = "connector_part_values_locked"
NOT_ALLOWED = "connector_host_selector_not_allowed"
AUDIT_ACTION = "agentcc.mcp_host_selector_changed"

VEC_URL = "https://mcp.vec-cloud.example.com/mcp"
VEC_REF = "vec-cloud/vec-mcp@1.0.0"
VEC_PART = "x-vec-cluster-url"
VEC_HOST = {VEC_PART: "https://abc123.c0.us-west3.vec.cloud"}
VEC_OTHER = {VEC_PART: "https://zzz789.c1.eu-west1.vec.cloud"}

SHOP_REF = "shop-api/shop-mcp@1.0.0"
SHOP_PART = "X-Shop-API-URL"
SHOP_HOST = {SHOP_PART: "https://store1.shop.cloud/graphql/"}

MIX_REF = "mixed-app/mixed-mcp@1.0.0"
MIX_URL_PART = "x-mixed-url"
MIX_ID_PART = "x-mixed-org"
MIX_VALUES = {MIX_URL_PART: "https://one.mixed.cloud", MIX_ID_PART: "orgval-4c19e7"}

TWIN_REF = "twin-cloud/twin-mcp@1.0.0"
TWIN_VALUES = {
    "x-twin-api-url": "https://api1.twin.cloud",
    "x-twin-ui-url": "https://ui1.twin.cloud",
}


def _put(app="vec-cloud"):
    return f"/agentcc/connectors/apps/{app}/part-values/"


def _selector(name, hosts, ports=None, **part):
    declared = {
        "in": "header",
        "name": name,
        "secret": False,
        "source": "customer",
        "kind": "host_selector",
        "hosts": hosts,
        "label": "Cluster URL",
        "help": "Your own cluster's address.",
        **part,
    }
    if ports is not None:
        declared["ports"] = ports
    return declared


def _host_bundle():
    data = _bundle()
    names = (
        ("vec-cloud", "Vec Cloud", "vec-mcp", "list_vectors"),
        ("shop-api", "Shop API", "shop-mcp", "list_products"),
        ("mixed-app", "Mixed App", "mixed-mcp", "list_things"),
        ("twin-cloud", "Twin Cloud", "twin-mcp", "list_twins"),
    )
    data["apps"] += [
        _app(
            app,
            title,
            f"{title}, which runs on a host each customer has.",
            category="data",
            categories=["data"],
            default=provider,
        )
        for app, title, provider, _ in names
    ]
    bearer = {
        "in": "header",
        "name": "Authorization",
        "prefix": "Bearer ",
        "secret": True,
        "label": "API key",
    }
    token = {"in": "header", "name": "X-Shop-Auth-Token", "secret": True}
    parts = {
        "vec-cloud": [bearer, _selector(VEC_PART, ["vec.cloud"])],
        "shop-api": [
            token,
            _selector(SHOP_PART, ["shop.cloud"], [8443], label="API URL"),
        ],
        "mixed-app": [
            bearer,
            _selector(MIX_URL_PART, ["mixed.cloud"]),
            {
                "in": "header",
                "name": MIX_ID_PART,
                "secret": False,
                "source": "customer",
                "label": "Organization ID",
            },
        ],
        "twin-cloud": [
            bearer,
            _selector("x-twin-api-url", ["twin.cloud"], label="API URL"),
            _selector("x-twin-ui-url", ["twin.cloud"], label="UI URL"),
        ],
    }
    data["providers"] += [
        _provider(
            app,
            provider,
            auth={"kind": "api_key", "credentialParts": parts[app]},
            default_posture="auto",
            tools=[_tool(tool)],
        )
        for app, _, provider, tool in names
    ]
    return data


@pytest.fixture(autouse=True)
def _host_catalog(bundle, probe):
    bundle(_host_bundle())
    for host, tool in (
        ("mcp.vec-cloud.example.com", "list_vectors"),
        ("mcp.shop-api.example.com", "list_products"),
        ("mcp.mixed-app.example.com", "list_things"),
        ("mcp.twin-cloud.example.com", "list_twins"),
    ):
        probe.listings[host] = [_probe_tool(_tool(tool))]


def _body(app, values, **extra):
    provider = {
        "vec-cloud": "vec-mcp",
        "shop-api": "shop-mcp",
        "mixed-app": "mixed-mcp",
        "twin-cloud": "twin-mcp",
    }[app]
    return {
        "provider": provider,
        "part_values": values,
        **_key(SECRET_2),
        **extra,
    }


def _added(auth_client, probe, pushes, app="vec-cloud", values=None):
    values = (
        values
        or {
            "vec-cloud": VEC_HOST,
            "shop-api": SHOP_HOST,
            "mixed-app": MIX_VALUES,
            "twin-cloud": TWIN_VALUES,
        }[app]
    )
    _ok(auth_client.post(_add(app), _body(app, values), format="json"), 201)
    probe.calls.clear()
    pushes.clear()


def _server(org, app="vec-cloud"):
    return _active(org).mcp["servers"][app]


def _audits(org):
    return list(
        AuditLog.no_workspace_objects.filter(organization=org, action=AUDIT_ACTION)
    )


def _row(org, app="vec-cloud"):
    return AgentccMCPCredential.objects.get(organization=org, server_id=app)


def _assert_none_of(values, *artifacts):
    text = "\n".join(
        a if isinstance(a, str) else json.dumps(a, default=str) for a in artifacts
    )
    for value in values:
        assert value not in text, value


def _vals(*groups):
    out = []
    for group in groups:
        out += list(group.values())
    return out


# --- The card ------------------------------------------------------------------


class TestTheCard:
    def test_a_host_selector_card_carries_its_kind_and_hosts(self, auth_client):
        app = _ok(auth_client.get(f"{CATALOG}vec-cloud/"))["result"]
        (provider,) = app["providers"]
        assert provider["credential"]["customer_parts"] == [
            {
                "in": "header",
                "name": VEC_PART,
                "label": "Cluster URL",
                "help": "Your own cluster's address.",
                "help_url": "",
                "kind": "host_selector",
                "hosts": ["vec.cloud"],
            }
        ]
        # No ports are declared, so none are shown.
        assert "ports" not in provider["credential"]["customer_parts"][0]

    def test_declared_ports_are_carried(self, auth_client):
        app = _ok(auth_client.get(f"{CATALOG}shop-api/"))["result"]
        (part,) = app["providers"][0]["credential"]["customer_parts"]
        assert part["kind"] == "host_selector"
        assert part["hosts"] == ["shop.cloud"] and part["ports"] == [8443]
        assert part["name"] == SHOP_PART and part["label"] == "API URL"

    def test_an_id_part_keeps_its_keys_beside_a_host_selector(self, auth_client):
        app = _ok(auth_client.get(f"{CATALOG}mixed-app/"))["result"]
        parts = app["providers"][0]["credential"]["customer_parts"]
        assert [p["name"] for p in parts] == [MIX_URL_PART, MIX_ID_PART]
        assert set(parts[0]) == {
            "in",
            "name",
            "label",
            "help",
            "help_url",
            "kind",
            "hosts",
        }
        assert set(parts[1]) == {"in", "name", "label", "help", "help_url"}

    def test_the_plan_exposes_it(self):
        plan = catalog.load_bundle().apps["shop-api"].plans["shop-mcp"]
        assert not isinstance(plan, catalog.Unavailable)
        (part,) = plan.credential.card()["customer_parts"]
        assert part["kind"] == "host_selector" and part["ports"] == [8443]

    def test_the_apps_are_addable(self, auth_client):
        listed = _listed(auth_client)
        for app in ("vec-cloud", "shop-api", "mixed-app", "twin-cloud"):
            assert app in listed, app


# --- Add -----------------------------------------------------------------------


GOOD_HOSTS = {
    "subdomain": "https://abc123.c0.us-west3.vec.cloud",
    "apex": "https://vec.cloud",
    "upper-case-host": "https://ABC123.Vec.Cloud",
    "a-label": "https://xn--9ca-test.vec.cloud",
    "path": "https://abc123.vec.cloud/graphql/",
    "path-no-slash": "https://abc123.vec.cloud/v1/graphql",
}

# value, id: refused by the selector rule (they pass the 1-253 ASCII rule)
BAD_HOSTS = {
    "another-domain": "https://abc123.evil.example.com",
    "name-as-prefix": "https://notvec.cloud",
    "domain-inside-another": "https://vec.cloud.evil.example.com",
    "domain-in-path": "https://evil.example.com/vec.cloud",
    "user-info": "https://vec.cloud@evil.example.com",
    "user-and-password": "https://user:pw@abc123.vec.cloud",
    "http": "http://abc123.vec.cloud",
    "no-scheme": "abc123.vec.cloud",
    "upper-case-scheme": "HTTPS://abc123.vec.cloud",
    "ipv4": "https://127.0.0.1",
    "ipv4-hex": "https://0x7f.1",
    "ipv4-with-vendor-path": "https://10.0.0.1/vec.cloud",
    "ipv6": "https://[::1]",
    "unlisted-port": "https://abc123.vec.cloud:8443",
    "default-port-written": "https://abc123.vec.cloud:443",
    "trailing-dot": "https://abc123.vec.cloud.",
    "query": "https://abc123.vec.cloud/?x=1",
    "fragment": "https://abc123.vec.cloud/#x",
    "backslash": "https://evil.example.com\\.vec.cloud",
    "percent": "https://abc123%2evec.cloud",
    "empty-label": "https://abc..vec.cloud",
    "dot-dot": "https://abc123.vec.cloud/../x",
    "dot-segment": "https://abc123.vec.cloud/./x",
    "only-the-scheme": "https://",
    "bad-path-character": "https://abc123.vec.cloud/a:b",
    "leading-hyphen-label": "https://-abc.vec.cloud",
}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestAdd:
    @pytest.mark.parametrize("value", GOOD_HOSTS.values(), ids=GOOD_HOSTS)
    def test_a_vendor_host_is_added_probed_and_stored(
        self, auth_client, user, pushes, probe, value
    ):
        body = _ok(
            auth_client.post(
                _add("vec-cloud"), _body("vec-cloud", {VEC_PART: value}), format="json"
            ),
            201,
        )
        assert body["result"]["part_values"] == {VEC_PART: value}
        (call,) = probe.calls
        assert call["catalog_ref"] == VEC_REF
        assert call["part_values"] == {VEC_PART: value}
        assert call["auth"]["value"] == SECRET_2
        assert _server(user.organization)["part_values"] == {VEC_PART: value}
        assert _row(user.organization).status == "active"

    def test_a_listed_port_is_taken(self, auth_client, user, pushes, probe):
        value = "https://store1.shop.cloud:8443/graphql"
        _ok(
            auth_client.post(
                _add("shop-api"),
                _body("shop-api", {SHOP_PART: value}),
                format="json",
            ),
            201,
        )
        assert probe.calls[0]["part_values"] == {SHOP_PART: value}

    def test_the_second_secret_free_app_sends_its_token_alone(
        self, auth_client, user, pushes, probe
    ):
        """Saleor-like: the token header is the only secret; the API URL is
        the selector."""
        _added(auth_client, probe, pushes, "shop-api")
        server = _server(user.organization, "shop-api")
        assert server["part_values"] == SHOP_HOST
        (row,) = AgentccMCPCredential.objects.filter(organization=user.organization)
        assert (
            row.status == "active" and SHOP_HOST[SHOP_PART] not in row.encrypted_secret
        )

    @pytest.mark.parametrize("value", BAD_HOSTS.values(), ids=BAD_HOSTS)
    def test_a_host_off_the_rule_is_refused_naming_the_part(
        self, auth_client, user, pushes, probe, value, caplog
    ):
        org = user.organization
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            response = auth_client.post(
                _add("vec-cloud"),
                _body("vec-cloud", {VEC_PART: value}),
                format="json",
            )
        refused = _refused(response, 400, HOST_REFUSED)
        assert VEC_PART in json.dumps(refused)
        _assert_none_of([value, SECRET_2], refused, logs, caplog.text)
        assert probe.calls == [] and pushes == []
        assert _versions(org) == 0
        assert not AgentccMCPCredential.objects.filter(organization=org).exists()
        assert _audits(org) == []

    def test_a_non_ascii_host_is_refused_as_an_invalid_value(
        self, auth_client, user, pushes, probe
    ):
        value = "https://abcé.vec.cloud"
        refused = _refused(
            auth_client.post(
                _add("vec-cloud"),
                _body("vec-cloud", {VEC_PART: value}),
                format="json",
            ),
            400,
            INVALID,
        )
        assert VEC_PART in json.dumps(refused) and value not in json.dumps(refused)
        assert probe.calls == [] and _versions(user.organization) == 0

    def test_the_value_rule_still_comes_first(self, auth_client, user, pushes, probe):
        refused = _refused(
            auth_client.post(
                _add("vec-cloud"),
                _body("vec-cloud", {VEC_PART: "https://a b.vec.cloud"}),
                format="json",
            ),
            400,
            INVALID,
        )
        assert "a b.vec.cloud" not in json.dumps(refused)

    def test_a_host_selector_is_still_required(self, auth_client, user, pushes, probe):
        _refused(
            auth_client.post(_add("vec-cloud"), _body("vec-cloud", {}), format="json"),
            400,
            MISSING,
        )
        assert probe.calls == []

    def test_an_id_part_is_not_held_to_the_allowlist(
        self, auth_client, user, pushes, probe
    ):
        values = {**MIX_VALUES, MIX_ID_PART: "https://evil.example.com"}
        _ok(
            auth_client.post(
                _add("mixed-app"), _body("mixed-app", values), format="json"
            ),
            201,
        )
        assert probe.calls[0]["part_values"] == values

    def test_a_host_selector_beside_an_id_part_is_held(
        self, auth_client, user, pushes, probe
    ):
        values = {**MIX_VALUES, MIX_URL_PART: "https://one.evil.example.com"}
        refused = _refused(
            auth_client.post(
                _add("mixed-app"), _body("mixed-app", values), format="json"
            ),
            400,
            HOST_REFUSED,
        )
        assert MIX_URL_PART in json.dumps(refused)
        assert MIX_ID_PART not in json.dumps(refused)
        assert probe.calls == [] and _versions(user.organization) == 0

    def test_each_of_two_selectors_is_held(self, auth_client, user, pushes, probe):
        values = {**TWIN_VALUES, "x-twin-ui-url": "https://ui1.evil.example.com"}
        refused = _refused(
            auth_client.post(
                _add("twin-cloud"), _body("twin-cloud", values), format="json"
            ),
            400,
            HOST_REFUSED,
        )
        assert "x-twin-ui-url" in json.dumps(refused)
        assert probe.calls == []


@pytest.mark.django_db
class TestTheService:
    def _plan(self, app="vec-cloud", provider="vec-mcp"):
        plan = catalog.load_bundle().apps[app].plans[provider]
        assert not isinstance(plan, catalog.Unavailable)
        return plan

    def test_checked_part_values_takes_a_vendor_host(self):
        got = self._plan().credential.checked_part_values(VEC_HOST)
        assert got == VEC_HOST

    @pytest.mark.parametrize(
        "value", ["https://evil.example.com", "http://a.vec.cloud"]
    )
    def test_checked_part_values_refuses_a_host_naming_the_part(self, value):
        with pytest.raises(catalog.ConnectorInvalid) as refused:
            self._plan().credential.checked_part_values({VEC_PART: value})
        assert refused.value.code == HOST_REFUSED
        assert VEC_PART in str(refused.value) and value not in str(refused.value)

    def test_checked_part_values_does_not_hold_an_id_part(self):
        plan = self._plan("mixed-app", "mixed-mcp")
        values = {**MIX_VALUES, MIX_ID_PART: "https://evil.example.com"}
        assert plan.credential.checked_part_values(values) == values

    def test_add_connector_refuses_a_host(self, user, pushes, probe):
        with pytest.raises(catalog.ConnectorInvalid) as refused:
            catalog.add_connector(
                user.organization,
                "vec-cloud",
                provider_id="vec-mcp",
                mode="agent",
                url_variables={},
                actor=user,
                credential=SECRET_2,
                part_values={VEC_PART: "https://evil.example.com"},
            )
        assert refused.value.code == HOST_REFUSED
        assert "evil.example.com" not in str(refused.value)
        assert probe.calls == []


# --- Edit: a host selector's value ---------------------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestEditAHostSelector:
    def test_it_detaches_the_stored_key_in_one_config_version(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        before = _versions(org)
        row = _row(org)
        assert row.status == "active"
        body = _ok(auth_client.put(_put(), {"part_values": VEC_OTHER}, format="json"))
        assert body["result"]["credential_detached"] is True
        assert body["result"]["part_values"] == VEC_OTHER
        # The key is not tried for a host it was not entered for.
        assert probe.calls == []
        # One version holds the new value and the detached state together.
        assert _versions(org) == before + 1
        server = _server(org)
        assert server["part_values"] == VEC_OTHER
        assert server["credential"]["state"] == "needs_reauth"
        row.refresh_from_db()
        assert row.status == "needs_reauth"
        assert str(row.pk) == str(server["credential"]["credential_id"])
        assert AgentccMCPCredential.objects.filter(organization=org).count() == 1

    def test_the_old_key_is_no_longer_pushed(self, auth_client, user, pushes, probe):
        _added(auth_client, probe, pushes)
        _ok(auth_client.put(_put(), {"part_values": VEC_OTHER}, format="json"))
        assert pushes, "the new config is pushed"
        for _, payload in pushes:
            assert SECRET_2 not in json.dumps(payload)
        pushed = pushes[-1][1]["mcp"]["servers"]["vec-cloud"]
        assert pushed["part_values"] == VEC_OTHER
        assert pushed["credential"]["state"] == "needs_reauth"

    def test_the_detached_key_is_not_probed_and_entering_it_again_reconnects(
        self, auth_client, user, pushes, probe
    ):
        from agentcc.services import mcp_credentials

        org = user.organization
        _added(auth_client, probe, pushes)
        row = _row(org)
        _ok(auth_client.put(_put(), {"part_values": VEC_OTHER}, format="json"))
        row.refresh_from_db()
        assert row.status == "needs_reauth"
        # A detached key is handed to no probe: nothing active names it.
        assert mcp_credentials.probe_auth(org, row.pk, user, VEC_URL) is None
        # The key is entered again through the vault, as for any lapsed key.
        change = mcp_credentials.create(
            org,
            "vec-cloud",
            kind=mcp_credentials.Kind.BEARER,
            value=SECRET_2,
            actor=user,
        )
        assert change.credential.status == "active"
        assert _server(org)["credential"]["state"] == "active"
        assert _server(org)["part_values"] == VEC_OTHER

    def test_an_id_edit_cannot_put_back_a_host_changed_while_it_was_probed(
        self, auth_client, user, pushes, probe
    ):
        from agentcc.models import AgentccOrgConfig
        from agentcc.services import connector_tool_listing

        org = user.organization
        _added(auth_client, probe, pushes, "mixed-app")
        moved = {**MIX_VALUES, MIX_URL_PART: "https://two.mixed.cloud"}
        real = connector_tool_listing.list_tools

        def racing(*args, **kwargs):
            # Another edit moves the host while this one is being probed.
            config = _active(org)
            mcp = copy.deepcopy(config.mcp)
            mcp["servers"]["mixed-app"]["part_values"] = moved
            AgentccOrgConfig.no_workspace_objects.filter(pk=config.pk).update(mcp=mcp)
            return real(*args, **kwargs)

        with patch.object(connector_tool_listing, "list_tools", side_effect=racing):
            response = auth_client.put(
                _put("mixed-app"),
                {"part_values": {**MIX_VALUES, MIX_ID_PART: "newval-9a2b"}},
                format="json",
            )
        assert response.status_code == 409, response.json()
        assert _server(org, "mixed-app")["part_values"] == moved
        assert _audits(org) == []
        assert "orgval-4c19e7" not in json.dumps(response.json())

    def test_an_unchanged_host_is_no_change(self, auth_client, user, pushes, probe):
        org = user.organization
        _added(auth_client, probe, pushes)
        before = _versions(org)
        body = _ok(auth_client.put(_put(), {"part_values": VEC_HOST}, format="json"))
        assert body["result"]["credential_detached"] is False
        (call,) = probe.calls
        assert call["auth"]["value"] == SECRET_2
        assert call["part_values"] == VEC_HOST
        assert _server(org)["credential"].get("state", "active") == "active"
        assert _row(org).status == "active"
        assert _audits(org) == []
        assert _versions(org) >= before

    def test_it_writes_one_audit_event(self, auth_client, user, pushes, probe):
        org = user.organization
        _added(auth_client, probe, pushes)
        row = _row(org)
        _ok(auth_client.put(_put(), {"part_values": VEC_OTHER}, format="json"))
        (event,) = _audits(org)
        assert event.scope == "organization"
        assert event.organization_id == org.pk
        assert event.actor_id == user.pk
        assert str(event.target_id) == str(row.pk)
        assert event.changes == {}
        assert event.metadata == {
            "server_id": "vec-cloud",
            "part": VEC_PART,
            "catalog_ref": VEC_REF,
            "credential_detached": True,
        }

    def test_the_audit_event_holds_no_value(self, auth_client, user, pushes, probe):
        org = user.organization
        _added(auth_client, probe, pushes)
        _ok(auth_client.put(_put(), {"part_values": VEC_OTHER}, format="json"))
        (event,) = _audits(org)
        everything = json.dumps(
            {
                "changes": event.changes,
                "metadata": event.metadata,
                "action": event.action,
                "target": str(event.target_id),
            }
        )
        _assert_none_of(
            _vals(VEC_HOST, VEC_OTHER) + ["vec.cloud", "abc123", "zzz789", SECRET_2],
            everything,
            str(event),
        )

    def test_the_audit_event_is_written_with_the_config_version(
        self, auth_client, user, pushes, probe
    ):
        """The credential row, the audit event and the config version stand
        or fall together: a config write that fails leaves none of them."""
        org = user.organization
        _added(auth_client, probe, pushes)
        before, config = _versions(org), _active(org)
        real = catalog.write_config_version_with

        def failing(organization, updater, **kwargs):
            def after(config_row):
                updater(config_row)
                raise RuntimeError("the config write fails")

            return real(organization, after, **kwargs)

        with patch.object(catalog, "write_config_version_with", failing):
            with pytest.raises(RuntimeError):
                catalog.edit_part_values(
                    org, "vec-cloud", part_values=VEC_OTHER, actor=user
                )
        assert _audits(org) == []
        assert _versions(org) == before and _active(org).pk == config.pk
        assert _server(org)["part_values"] == VEC_HOST
        assert _row(org).status == "active"
        assert _server(org)["credential"].get("state", "active") == "active"

    def test_the_value_is_in_no_log_or_body(
        self, auth_client, user, pushes, probe, caplog
    ):
        _added(auth_client, probe, pushes)
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            response = auth_client.put(
                _put(), {"part_values": VEC_OTHER}, format="json"
            )
        assert response.status_code == 200
        text = response.content.decode()
        assert VEC_OTHER[VEC_PART] not in logs.__repr__()
        _assert_none_of(_vals(VEC_HOST, VEC_OTHER) + [SECRET_2], logs, caplog.text)
        assert SECRET_2 not in text

    @pytest.mark.parametrize(
        "value",
        ["https://evil.example.com", "http://a.vec.cloud", "https://a.vec.cloud?x=1"],
    )
    def test_an_off_allowlist_host_is_refused_changing_nothing(
        self, auth_client, user, pushes, probe, value, caplog
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        before, config = _versions(org), _active(org)
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            response = auth_client.put(
                _put(), {"part_values": {VEC_PART: value}}, format="json"
            )
        refused = _refused(response, 400, HOST_REFUSED)
        assert VEC_PART in json.dumps(refused)
        _assert_none_of([value], refused, logs, caplog.text)
        assert probe.calls == [] and pushes == []
        assert _versions(org) == before and _active(org).pk == config.pk
        assert _server(org)["part_values"] == VEC_HOST
        assert _row(org).status == "active"
        assert _audits(org) == []

    def test_a_probe_that_is_refused_is_not_reached_for_a_host_change(
        self, auth_client, user, pushes, probe
    ):
        """A host change is detached, not probed, so a failing gateway probe
        does not stop it."""
        org = user.organization
        _added(auth_client, probe, pushes)
        probe.answer = (200, {"ok": False, "latency_ms": 3, "error": "auth_required"})
        _ok(auth_client.put(_put(), {"part_values": VEC_OTHER}, format="json"))
        assert probe.calls == []
        assert _row(org).status == "needs_reauth"

    def test_a_plain_member_is_refused_by_the_view(
        self, auth_client, user, workspace, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        client, _ = _member(org, workspace)
        before = _versions(org)
        response = client.put(_put(), {"part_values": VEC_OTHER}, format="json")
        assert response.status_code == 403, response.json()
        assert probe.calls == [] and pushes == [] and _versions(org) == before
        assert _row(org).status == "active" and _audits(org) == []
        assert _server(org)["part_values"] == VEC_HOST

    def test_the_service_refuses_an_actor_without_the_credential_right(
        self, auth_client, user, workspace, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes)
        _, member = _member(org, workspace)
        before = _versions(org)
        with pytest.raises(catalog.ConnectorForbidden) as refused:
            catalog.edit_part_values(
                org, "vec-cloud", part_values=VEC_OTHER, actor=member
            )
        assert refused.value.code == NOT_ALLOWED
        assert VEC_OTHER[VEC_PART] not in str(refused.value)
        assert _versions(org) == before and pushes == [] and probe.calls == []
        assert _row(org).status == "active" and _audits(org) == []
        assert _server(org)["part_values"] == VEC_HOST

    def test_the_service_detaches_for_an_admin(self, auth_client, user, pushes, probe):
        org = user.organization
        _added(auth_client, probe, pushes)
        result = catalog.edit_part_values(
            org, "vec-cloud", part_values=VEC_OTHER, actor=user
        )
        assert result["credential_detached"] is True
        assert _row(org).status == "needs_reauth"
        assert len(_audits(org)) == 1

    def test_a_second_selector_edit_after_a_detach_changes_the_value_again(
        self, auth_client, user, pushes, probe
    ):
        """The credential is already detached: the edit still takes the new
        value, and writes its event for the credential row."""
        org = user.organization
        _added(auth_client, probe, pushes)
        _ok(auth_client.put(_put(), {"part_values": VEC_OTHER}, format="json"))
        third = {VEC_PART: "https://third.vec.cloud"}
        body = _ok(auth_client.put(_put(), {"part_values": third}, format="json"))
        assert body["result"]["credential_detached"] is True
        assert _server(org)["part_values"] == third
        assert _row(org).status == "needs_reauth"
        assert len(_audits(org)) == 2


# --- Edit: an ID or slug beside a host selector --------------------------------


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("drift_free")
class TestEditAnIdBesideAHostSelector:
    def test_an_id_only_change_keeps_the_key_and_probes_once(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes, "mixed-app")
        new = {**MIX_VALUES, MIX_ID_PART: "orgval-91b0aa"}
        body = _ok(
            auth_client.put(_put("mixed-app"), {"part_values": new}, format="json")
        )
        assert body["result"]["credential_detached"] is False
        (call,) = probe.calls
        assert call["auth"]["value"] == SECRET_2 and call["part_values"] == new
        server = _server(org, "mixed-app")
        assert server["part_values"] == new
        assert server["credential"].get("state", "active") == "active"
        assert _row(org, "mixed-app").status == "active"
        assert _audits(org) == []

    def test_a_host_change_beside_unchanged_ids_detaches(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes, "mixed-app")
        new = {**MIX_VALUES, MIX_URL_PART: "https://two.mixed.cloud"}
        body = _ok(
            auth_client.put(_put("mixed-app"), {"part_values": new}, format="json")
        )
        assert body["result"]["credential_detached"] is True
        assert probe.calls == []
        assert _row(org, "mixed-app").status == "needs_reauth"
        (event,) = _audits(org)
        assert event.metadata["part"] == MIX_URL_PART
        assert event.metadata["catalog_ref"] == MIX_REF

    def test_both_kinds_changing_follows_the_host_rule(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes, "mixed-app")
        new = {MIX_URL_PART: "https://two.mixed.cloud", MIX_ID_PART: "orgval-91b0aa"}
        body = _ok(
            auth_client.put(_put("mixed-app"), {"part_values": new}, format="json")
        )
        assert body["result"]["credential_detached"] is True
        assert probe.calls == []
        assert _server(org, "mixed-app")["part_values"] == new
        assert _row(org, "mixed-app").status == "needs_reauth"
        # One event for the one host selector, none for the ID.
        (event,) = _audits(org)
        assert event.metadata["part"] == MIX_URL_PART
        _assert_none_of(
            _vals(MIX_VALUES, new),
            json.dumps(event.metadata),
            json.dumps(event.changes),
        )

    def test_a_plain_id_change_by_the_service_needs_no_host_right(
        self, auth_client, user, workspace, pushes, probe
    ):
        """Only a host selector's change takes the credential permission; the
        ID rule is the earlier one, so the service takes an ID-only change
        from any actor it is called for (the view still asks an admin)."""
        org = user.organization
        _added(auth_client, probe, pushes, "mixed-app")
        _, member = _member(org, workspace)
        new = {**MIX_VALUES, MIX_ID_PART: "orgval-91b0aa"}
        result = catalog.edit_part_values(
            org, "mixed-app", part_values=new, actor=member
        )
        assert result["credential_detached"] is False
        assert _audits(org) == []

    def test_an_off_allowlist_host_beside_an_id_change_is_refused(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes, "mixed-app")
        before = _versions(org)
        new = {
            MIX_URL_PART: "https://two.evil.example.com",
            MIX_ID_PART: "orgval-91b0aa",
        }
        _refused(
            auth_client.put(_put("mixed-app"), {"part_values": new}, format="json"),
            400,
            HOST_REFUSED,
        )
        assert probe.calls == [] and _versions(org) == before
        assert _server(org, "mixed-app")["part_values"] == MIX_VALUES
        assert _row(org, "mixed-app").status == "active" and _audits(org) == []

    def test_one_event_for_each_changed_host_selector(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes, "twin-cloud")
        row = _row(org, "twin-cloud")
        new = {
            "x-twin-api-url": "https://api2.twin.cloud",
            "x-twin-ui-url": "https://ui2.twin.cloud",
        }
        _ok(auth_client.put(_put("twin-cloud"), {"part_values": new}, format="json"))
        events = _audits(org)
        assert sorted(e.metadata["part"] for e in events) == sorted(new)
        for event in events:
            assert str(event.target_id) == str(row.pk)
            assert event.metadata["server_id"] == "twin-cloud"
            assert event.metadata["catalog_ref"] == TWIN_REF
            assert event.metadata["credential_detached"] is True
            assert set(event.metadata) == {
                "server_id",
                "part",
                "catalog_ref",
                "credential_detached",
            }

    def test_only_the_changed_selector_has_an_event(
        self, auth_client, user, pushes, probe
    ):
        org = user.organization
        _added(auth_client, probe, pushes, "twin-cloud")
        new = {**TWIN_VALUES, "x-twin-ui-url": "https://ui2.twin.cloud"}
        _ok(auth_client.put(_put("twin-cloud"), {"part_values": new}, format="json"))
        (event,) = _audits(org)
        assert event.metadata["part"] == "x-twin-ui-url"


# --- The generic config write cannot change a host selector --------------------


def _seed_vec(organization, values=None):
    from agentcc.models.org_config import AgentccOrgConfig

    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {
                "vec-cloud": {
                    "url": VEC_URL,
                    "transport": "http",
                    "catalog_ref": VEC_REF,
                    "part_values": dict(values or VEC_HOST),
                }
            },
        },
    )


@pytest.mark.integration
@pytest.mark.api
class TestAnOrgWriteCannotChangeAHostSelector:
    @pytest.mark.parametrize("route", ["org-configs", "update-mcp-server"])
    def test_the_write_is_locked(
        self, auth_client, organization, gateway_pushes, route
    ):
        stored = _seed_vec(organization)
        mcp = copy.deepcopy(stored.mcp)
        mcp["servers"]["vec-cloud"]["part_values"] = {
            VEC_PART: "https://forged.vec.cloud"
        }
        if route == "org-configs":
            response = auth_client.post(ORG_CONFIGS, {"mcp": mcp}, format="json")
        else:
            response = auth_client.post(
                UPDATE_SERVER,
                {"server_id": "vec-cloud", "config": mcp["servers"]["vec-cloud"]},
                format="json",
            )
        body = response.json()
        assert response.status_code == 400, body
        assert body["code"] == LOCKED
        assert "forged" not in json.dumps(body)
        assert _versions(organization) == 1
        assert _active(organization).mcp == stored.mcp
        assert not any(push.called for push in gateway_pushes)
        assert AuditLog.no_workspace_objects.filter(action=AUDIT_ACTION).count() == 0

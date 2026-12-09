"""REST providers with a host selector or with HTTP Basic, on the catalog site.

A ``rest`` provider is served by the operator's connector runtime, which calls
the vendor's own REST API. Two more credential shapes are served for it:

- one host selector (``kind: host_selector``, ``source: customer``): the
  customer's own vendor host, ``https://<host>[:port]`` and nothing else (no
  path, not even a trailing slash), in lower case, on one of ``hosts``;
- HTTP Basic in three forms, all through ``credentialParts``: (a) a secret
  ``Authorization`` part with ``scheme: basic`` and a ``basicPassword``; (b) one
  secret part, not Authorization, with ``basicUser`` (the key is the
  password); (c) two secret parts, not Authorization, with ``basicRole`` user
  and password. ``basicUser`` and ``basicRole`` are for ``kind: rest`` only.

The synthetic bundles here are written without the schema check (the schema
copy under test may not know the new part fields yet).
"""

import copy
import json
import logging

import pytest
from structlog.testing import capture_logs

from agentcc.services import connector_catalog as catalog
from agentcc.tests import test_connector_catalog as _test_connector_catalog
from agentcc.tests.test_connector_catalog import (  # noqa: F401 (fixtures)
    SECRET,
    SECRET_2,
    _active,
    _add,
    _app,
    _bundle,
    _key,
    _ok,
    _probe_tool,
    _provider,
    _refused,
    _tool,
    probe_budget,
)

# Shared fixtures, bound by name so pytest finds them in this module.
bundle = _test_connector_catalog.bundle
drift_free = _test_connector_catalog.drift_free
probe = _test_connector_catalog.probe
pushes = _test_connector_catalog.pushes

CATALOG = "/agentcc/connectors/catalog/"
RUNTIME = "https://connectors.example.test"
RUNTIME_HOST = "connectors.example.test"

HOST_REFUSED = "connector_part_value_host_refused"
INVALID = "connector_part_value_invalid"
MISSING = "connector_part_value_missing"

SHOP_PART = "X-Shop-Host"
SHOP_VALUE = "https://acme.myshopify.com"
UNPLACED = catalog.PARTS_NOT_APPLIED


@pytest.fixture(autouse=True)
def runtime(monkeypatch):
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", RUNTIME)


def _secret_part(name, **extra):
    return {"in": "header", "name": name, "secret": True, **extra}


def _selector(name=SHOP_PART, hosts=("myshopify.com",), ports=(8443,), **extra):
    part = {
        "in": "header",
        "name": name,
        "secret": False,
        "source": "customer",
        "kind": "host_selector",
        "hosts": list(hosts),
        "label": "Store URL",
        "help": "The address of your own store.",
        "helpUrl": "https://help.myshopify.example/store-url",
        **extra,
    }
    if ports:
        part["ports"] = list(ports)
    return part


# app id, kind of provider, credential parts
APPS = {
    "shopx": ("rest", [_secret_part("X-Shop-Token"), _selector()]),
    "twohosts": (
        "rest",
        [
            _secret_part("X-Shop-Token"),
            _selector("X-Host-A", ("a.example",)),
            _selector("X-Host-B", ("b.example",)),
        ],
    ),
    "basica": (
        "rest",
        [_secret_part("Authorization", scheme="basic", basicPassword="x")],
    ),
    "basicb": ("rest", [_secret_part("X-Api-Key", basicUser="apiuser")]),
    "basicc": (
        "rest",
        [
            _secret_part("X-User-Id", basicRole="user", label="User ID"),
            _secret_part("X-Api-Secret", basicRole="password", label="Secret"),
        ],
    ),
    "basicbhost": (
        "rest",
        [_secret_part("X-Api-Key", basicUser="apiuser"), _selector()],
    ),
    "vendoruser": ("vendor_mcp", [_secret_part("X-Api-Key", basicUser="apiuser")]),
    "vendorrole": (
        "vendor_mcp",
        [
            _secret_part("X-User-Id", basicRole="user"),
            _secret_part("X-Api-Secret", basicRole="password"),
        ],
    ),
    "vendorhost": (
        "vendor_mcp",
        [_secret_part("X-Shop-Token"), _selector("X-Vendor-Host", ("vendor.cloud",))],
    ),
}


def _write(bundle, apps=APPS, tweak=None):
    data = _bundle()
    for app, (kind, parts) in apps.items():
        data["apps"].append(
            _app(
                app,
                app.capitalize(),
                f"{app}, with a host or HTTP Basic.",
                category="data",
                categories=["data"],
                default="futureagi-rest" if kind == "rest" else "vendor-mcp",
            )
        )
        auth = {"kind": "api_key", "credentialParts": copy.deepcopy(parts)}
        if kind == "rest":
            record = _provider(
                app,
                "futureagi-rest",
                auth=auth,
                tools=[_tool("list_things")],
                transport={
                    "kind": "http",
                    "url": f"https://{{connectorsHost}}/{app}/mcp",
                    "variant": "streamable",
                },
                kind="rest",
                publisher="futureagi",
                default_posture="auto",
            )
        else:
            record = _provider(
                app,
                "vendor-mcp",
                auth=auth,
                tools=[_tool("list_things")],
                default_posture="auto",
            )
        data["providers"].append(record)
    if tweak:
        tweak(data)
    bundle(raw=json.dumps(data))


@pytest.fixture(autouse=True)
def _rest_catalog(bundle, probe):
    _write(bundle)
    probe.listings[RUNTIME_HOST] = [_probe_tool(_tool("list_things"))]
    probe.listings["mcp.vendorhost.example.com"] = [_probe_tool(_tool("list_things"))]


def _plan(app):
    provider = "futureagi-rest" if APPS[app][0] == "rest" else "vendor-mcp"
    return catalog.load_bundle().apps[app].plans[provider]


def _post(client, app, body):
    provider = "futureagi-rest" if APPS[app][0] == "rest" else "vendor-mcp"
    return client.post(_add(app), {"provider": provider, **body}, format="json")


def _pushed_secret(pushes, app):
    return pushes[-1][1]["mcp"]["servers"][app]["credential"]["secret"]


# --- (a) the host selector on a rest provider ----------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestRestHostSelector:
    def test_the_rest_plan_accepts_a_host_selector(self):
        plan = _plan("shopx")
        assert isinstance(plan, catalog.Plan), plan
        assert plan.kind == "rest"
        assert plan.url_template == f"{RUNTIME}/shopx/mcp"
        assert plan.url_variables == {}
        (part,) = plan.credential.card()["customer_parts"]
        assert part == {
            "in": "header",
            "name": SHOP_PART,
            "label": "Store URL",
            "help": "The address of your own store.",
            "help_url": "https://help.myshopify.example/store-url",
            "kind": "host_selector",
            "hosts": ["myshopify.com"],
            "ports": [8443],
        }

    @pytest.mark.usefixtures("drift_free")
    def test_the_add_form_shows_the_host_field_with_label_help_and_url(
        self, auth_client
    ):
        body = _ok(auth_client.get(f"{CATALOG}shopx/"))["result"]
        (provider,) = body["providers"]
        assert provider["kind"] == "rest"
        (part,) = provider["credential"]["customer_parts"]
        assert part["name"] == SHOP_PART and part["kind"] == "host_selector"
        assert part["label"] == "Store URL"
        assert part["help"] == "The address of your own store."
        assert part["help_url"] == "https://help.myshopify.example/store-url"
        assert part["hosts"] == ["myshopify.com"] and part["ports"] == [8443]

    def test_more_than_one_host_selector_is_not_served(self):
        plan = _plan("twohosts")
        assert isinstance(plan, catalog.Unavailable)
        assert plan.code == UNPLACED

    def test_a_host_selector_that_is_not_a_header_part_is_not_served(self, bundle):
        def tweak(data):
            part = next(
                p
                for p in next(r for r in data["providers"] if r["app"] == "shopx")[
                    "auth"
                ]["credentialParts"]
                if p.get("kind") == "host_selector"
            )
            part["in"] = "query"

        _write(bundle, tweak=tweak)
        plan = _plan("shopx")
        assert isinstance(plan, catalog.Unavailable)

    @pytest.mark.usefixtures("drift_free")
    def test_a_rest_host_is_added_probed_and_pushed(
        self, auth_client, user, pushes, probe
    ):
        value = "https://acme.myshopify.com:8443"
        body = _ok(
            _post(
                auth_client,
                "shopx",
                {"part_values": {SHOP_PART: value}, **_key()},
            ),
            201,
        )
        assert body["result"]["part_values"] == {SHOP_PART: value}
        (call,) = probe.calls
        assert call["url"] == f"{RUNTIME}/shopx/mcp"
        assert call["part_values"] == {SHOP_PART: value}
        assert call["auth"]["header"] == "X-Shop-Token"
        server = _active(user.organization).mcp["servers"]["shopx"]
        assert server["part_values"] == {SHOP_PART: value}
        assert pushes[-1][1]["mcp"]["servers"]["shopx"]["part_values"] == {
            SHOP_PART: value
        }
        assert _pushed_secret(pushes, "shopx") == {
            "type": "api_key",
            "header": "X-Shop-Token",
            "value": SECRET,
        }

    def test_the_host_is_required(self, auth_client, pushes, probe):
        refused = _refused(
            _post(auth_client, "shopx", {"part_values": {}, **_key()}), 400, MISSING
        )
        assert SHOP_PART in json.dumps(refused)
        assert probe.calls == [] and pushes == []


# value, the rule the refusal names (a word its message carries)
REFUSED_HOSTS = {
    "sibling-domain": ("https://acme.example.org", "vendor's domains"),
    "lookalike-suffix": ("https://evilmyshopify.com", "vendor's domains"),
    "ip-address": ("https://203.0.113.7", "IP address"),
    "ip-with-listed-port": ("https://203.0.113.7:8443", "IP address"),
    "zoned-literal": ("https://[fe80::1%25eth0]", "escape"),
    "bracketed-literal": ("https://[fe80::1]", "IP address"),
    "user-info": ("https://acme.myshopify.com@evil.example.org", "user info"),
    "path": ("https://acme.myshopify.com/admin", "path"),
    "query": ("https://acme.myshopify.com?x=1", "query"),
    "fragment": ("https://acme.myshopify.com#x", "fragment"),
    "unlisted-port": ("https://acme.myshopify.com:9999", "port"),
    "uppercase": ("https://ACME.myshopify.com", "lower case"),
    "trailing-dot": ("https://acme.myshopify.com.", "no usable host"),
    "trailing-slash": ("https://acme.myshopify.com/", "path"),
    "trailing-slash-with-port": ("https://acme.myshopify.com:8443/", "path"),
    "http": ("http://acme.myshopify.com", "https"),
}

ACCEPTED_HOSTS = (
    "https://acme.myshopify.com",
    "https://myshopify.com",
    "https://a.b.myshopify.com",
    "https://acme.myshopify.com:8443",
    "https://xn--9ca-test.myshopify.com",
)


@pytest.mark.integration
@pytest.mark.api
class TestRestHostValues:
    @pytest.mark.parametrize("value", ACCEPTED_HOSTS)
    def test_an_exact_vendor_host_is_taken(self, value):
        plan = _plan("shopx")
        assert plan.credential.checked_part_values({SHOP_PART: value}) == {
            SHOP_PART: value
        }

    @pytest.mark.parametrize(
        "value,rule", REFUSED_HOSTS.values(), ids=list(REFUSED_HOSTS)
    )
    def test_a_refused_host_names_the_rule_and_never_the_value(self, value, rule):
        plan = _plan("shopx")
        with pytest.raises(catalog.ConnectorInvalid) as raised:
            plan.credential.checked_part_values({SHOP_PART: value})
        assert raised.value.code == HOST_REFUSED
        message = str(raised.value)
        assert message.startswith(f"part_values.{SHOP_PART} ")
        assert rule in message, message
        assert value not in message
        # None of the value's own parts is quoted either.
        for piece in ("evil.example.org", "203.0.113.7", "fe80", "x=1", "/admin"):
            if piece in value:
                assert piece not in message, piece

    def test_a_non_ascii_host_is_refused_without_the_value(self):
        plan = _plan("shopx")
        value = "https://acmé.myshopify.com"
        with pytest.raises(catalog.ConnectorInvalid) as raised:
            plan.credential.checked_part_values({SHOP_PART: value})
        assert raised.value.code in (INVALID, HOST_REFUSED)
        assert "ASCII" in str(raised.value) or "xn--" in str(raised.value)
        assert value not in str(raised.value) and "acmé" not in str(raised.value)

    @pytest.mark.parametrize(
        "value,rule", REFUSED_HOSTS.values(), ids=list(REFUSED_HOSTS)
    )
    def test_an_add_with_a_refused_host_stores_and_sends_nothing(
        self, auth_client, user, pushes, probe, caplog, value, rule
    ):
        with capture_logs() as logs, caplog.at_level(logging.DEBUG):
            response = _post(
                auth_client,
                "shopx",
                {"part_values": {SHOP_PART: value}, **_key(SECRET_2)},
            )
        refused = _refused(response, 400, HOST_REFUSED)
        assert SHOP_PART in json.dumps(refused) and rule in json.dumps(refused)
        for text in (json.dumps(refused), json.dumps(logs, default=str), caplog.text):
            assert value not in text and SECRET_2 not in text
        assert probe.calls == [] and pushes == []

    def test_a_vendor_mcp_host_keeps_its_own_rule(self):
        """The REST rule is for rest providers: a vendor MCP host selector
        still takes a path and a host in any case."""
        plan = _plan("vendorhost")
        part = "X-Vendor-Host"
        for value in (
            "https://ABC.Vendor.Cloud",
            "https://abc.vendor.cloud/graphql/",
            "https://abc.vendor.cloud/",
        ):
            assert plan.credential.checked_part_values({part: value}) == {part: value}
        with pytest.raises(catalog.ConnectorInvalid) as raised:
            plan.credential.checked_part_values({part: "https://abc.other.cloud"})
        assert raised.value.code == HOST_REFUSED


# --- (b) HTTP Basic -------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
class TestRestBasic:
    def test_all_three_forms_are_served(self):
        for app in ("basica", "basicb", "basicc", "basicbhost"):
            assert isinstance(_plan(app), catalog.Plan), app

    @pytest.mark.usefixtures("drift_free")
    def test_form_a_sends_the_key_as_the_user_of_the_declared_password(
        self, auth_client, pushes, probe
    ):
        _ok(_post(auth_client, "basica", _key()), 201)
        assert _pushed_secret(pushes, "basica") == {
            "type": "api_key",
            "header": "Authorization",
            "value": SECRET,
        }
        (call,) = probe.calls
        # base64("<key>:x"), as the gateway sends it.
        import base64

        expected = "Basic " + base64.b64encode(f"{SECRET}:x".encode()).decode()
        assert call["auth"]["value"] == expected

    @pytest.mark.usefixtures("drift_free")
    def test_form_b_pushes_the_key_alone_in_its_own_header(
        self, auth_client, user, pushes, probe
    ):
        body = _ok(_post(auth_client, "basicb", _key()), 201)
        assert _pushed_secret(pushes, "basicb") == {
            "type": "api_key",
            "header": "X-Api-Key",
            "value": SECRET,
        }
        (call,) = probe.calls
        assert call["auth"]["header"] == "X-Api-Key"
        assert call["auth"]["value"] == SECRET
        assert body["result"]["credential"]["name"] == "X-Api-Key"
        assert "apiuser" not in json.dumps(pushes[-1][1]["mcp"]["servers"]["basicb"])

    def test_form_b_with_a_host_selector_pushes_both(self, auth_client, pushes, probe):
        _ok(
            _post(
                auth_client,
                "basicbhost",
                {"part_values": {SHOP_PART: SHOP_VALUE}, **_key()},
            ),
            201,
        )
        server = pushes[-1][1]["mcp"]["servers"]["basicbhost"]
        assert server["part_values"] == {SHOP_PART: SHOP_VALUE}
        assert server["credential"]["secret"]["header"] == "X-Api-Key"

    def test_form_b_card_names_the_basic_user(self):
        # The connect form says the key is sent as HTTP Basic, never in the
        # header the gateway hands it to the runtime in.
        assert _plan("basicb").credential.card()["basic_user"] == "apiuser"
        assert _plan("basicbhost").credential.card()["basic_user"] == "apiuser"

    def test_other_cards_name_no_basic_user(self):
        for app in ("basica", "basicc", "shopx"):
            assert "basic_user" not in _plan(app).credential.card(), app

    @pytest.mark.usefixtures("drift_free")
    def test_form_c_card_names_both_parts(self, auth_client):
        body = _ok(auth_client.get(f"{CATALOG}basicc/"))["result"]
        card = body["providers"][0]["credential"]
        assert [(p["name"], p["role"], p["label"]) for p in card["parts"]] == [
            ("X-User-Id", "user", "User ID"),
            ("X-Api-Secret", "password", "Secret"),
        ]

    @pytest.mark.usefixtures("drift_free")
    def test_form_c_pushes_each_part_under_its_declared_name(
        self, auth_client, user, pushes, probe
    ):
        _ok(
            _post(
                auth_client,
                "basicc",
                {
                    "credential": {
                        "parts": {"X-User-Id": "user-1234", "X-Api-Secret": SECRET}
                    }
                },
            ),
            201,
        )
        assert _pushed_secret(pushes, "basicc") == {
            "type": "api_key",
            "header": "X-User-Id",
            "value": "user-1234",
            "parts": [{"in": "header", "name": "X-Api-Secret", "value": SECRET}],
        }
        (call,) = probe.calls
        assert call["auth"]["header"] == "X-User-Id"
        assert call["auth"]["value"] == "user-1234"
        assert call["auth"]["parts"] == [
            {"in": "header", "name": "X-Api-Secret", "value": SECRET}
        ]
        # Neither part is in the stored org config.
        stored = json.dumps(_active(user.organization).mcp, default=str)
        assert "user-1234" not in stored and SECRET not in stored

    @pytest.mark.parametrize("missing", ["X-User-Id", "X-Api-Secret"])
    def test_form_c_refuses_a_missing_part(self, auth_client, pushes, probe, missing):
        parts = {"X-User-Id": "user-1234", "X-Api-Secret": SECRET}
        del parts[missing]
        refused = _refused(
            _post(auth_client, "basicc", {"credential": {"parts": parts}}),
            400,
            catalog.CREDENTIAL_INVALID,
        )
        assert missing in json.dumps(refused)
        assert "user-1234" not in json.dumps(refused) and SECRET not in json.dumps(
            refused
        )
        assert probe.calls == [] and pushes == []

    def test_form_c_refuses_a_part_it_does_not_declare(
        self, auth_client, pushes, probe
    ):
        parts = {"X-User-Id": "user-1234", "X-Api-Secret": SECRET, "X-Other": "v"}
        _refused(
            _post(auth_client, "basicc", {"credential": {"parts": parts}}),
            400,
            catalog.CREDENTIAL_INVALID,
        )
        assert probe.calls == [] and pushes == []

    def test_form_c_refuses_one_value(self, auth_client, pushes, probe):
        _refused(_post(auth_client, "basicc", _key()), 400, catalog.CREDENTIAL_INVALID)
        assert probe.calls == [] and pushes == []

    def test_a_single_key_provider_refuses_parts(self, auth_client, pushes, probe):
        _refused(
            _post(auth_client, "basicb", {"credential": {"parts": {"a": "b"}}}),
            400,
            catalog.CREDENTIAL_INVALID,
        )
        assert probe.calls == [] and pushes == []

    def test_a_missing_key_is_refused_for_form_b(self, auth_client, pushes, probe):
        _refused(_post(auth_client, "basicb", {}), 400, catalog.CREDENTIAL_REQUIRED)
        assert probe.calls == [] and pushes == []


def _mutate(bundle, app, change):
    def tweak(data):
        record = next(r for r in data["providers"] if r["app"] == app)
        change(record["auth"]["credentialParts"])

    _write(bundle, tweak=tweak)


@pytest.mark.integration
class TestBasicDeclarations:
    @pytest.mark.parametrize("app", ["vendoruser", "vendorrole"])
    def test_basic_fields_on_a_vendor_mcp_provider_are_refused(self, app):
        plan = _plan(app)
        assert isinstance(plan, catalog.Unavailable)
        assert plan.code == UNPLACED

    @pytest.mark.parametrize(
        "change",
        [
            lambda parts: parts[0].update(basicUser="a:b"),
            lambda parts: parts[0].update(basicUser=""),
            lambda parts: parts[0].update(basicUser="x" * 17),
            lambda parts: parts[0].update(basicUser="has space"),
            lambda parts: parts[0].update(prefix="Bearer "),
            lambda parts: parts[0].update(scheme="basic", basicPassword="x"),
            lambda parts: parts[0].update(basicPassword="x"),
            lambda parts: parts[0].update(basicRole="user"),
            lambda parts: parts[0].update(name="Authorization"),
            lambda parts: parts[0].update(secret=False, value="v"),
            lambda parts: parts[0].update(**{"in": "query"}),
        ],
        ids=[
            "user-with-colon",
            "empty-user",
            "long-user",
            "user-with-space",
            "with-prefix",
            "with-scheme",
            "with-basic-password",
            "user-and-role",
            "authorization-header",
            "not-secret",
            "not-a-header",
        ],
    )
    def test_a_bad_form_b_part_is_not_served(self, bundle, change):
        _mutate(bundle, "basicb", change)
        assert isinstance(_plan("basicb"), catalog.Unavailable)

    @pytest.mark.parametrize(
        "change",
        [
            lambda parts: parts[0].update(basicRole="admin"),
            lambda parts: parts[1].update(basicRole="user"),
            lambda parts: (
                parts[1].update(basicRole="user") or parts[0].update(basicRole="user")
            ),
            lambda parts: parts[1].pop("basicRole"),
            lambda parts: parts[0].pop("basicRole"),
            lambda parts: parts[1].update(name="Authorization"),
            lambda parts: parts[0].update(prefix="Token "),
            lambda parts: parts[0].update(basicUser="apiuser"),
            lambda parts: parts.append(_secret_part("X-Third", basicRole="password")),
        ],
        ids=[
            "bad-role",
            "two-users",
            "no-password-role",
            "one-role-only",
            "other-role-only",
            "authorization-part",
            "with-prefix",
            "role-and-user",
            "three-parts",
        ],
    )
    def test_a_bad_form_c_pair_is_not_served(self, bundle, change):
        _mutate(bundle, "basicc", change)
        assert isinstance(_plan("basicc"), catalog.Unavailable)

    def test_two_secret_parts_without_roles_stay_unserved(self, bundle):
        def change(parts):
            for part in parts:
                part.pop("basicRole")

        _mutate(bundle, "basicc", change)
        plan = _plan("basicc")
        assert isinstance(plan, catalog.Unavailable) and plan.code == UNPLACED

    def test_form_a_stays_as_it_was(self):
        plan = _plan("basica")
        assert plan.credential.basic_password == "x"
        assert plan.credential.header_name == "Authorization"

"""FutureAGI's API-key REST apps (batch 9: Discord, Printify, ShipEngine, Adyen,
OpenAI) on the catalog site.

A ``rest`` provider is FutureAGI's own MCP server over the vendor's REST API,
served by the operator's ``agentcc-connectors`` runtime at
``<runtime>/<app>/mcp``. The catalog site serves it as an ordinary API-key
server once the operator sets ``AGENTCC_CONNECTORS_RUNTIME_URL``; without it
the app stays coming soon (connector_kind_not_served). google-tasks, a rest
provider that signs people in, is not served by this path.
"""

import json

import pytest

from agentcc.services import connector_catalog as catalog
from agentcc.tests import test_connector_catalog as _test_connector_catalog
from agentcc.tests.test_connector_catalog import (  # noqa: F401  (autouse fixtures)
    CATALOG,
    SECRET,
    _active,
    _add,
    _key,
    _ok,
    _whole_catalog,
    probe_budget,
)

# Shared fixtures, bound by name so pytest finds them in this module.
probe = _test_connector_catalog.probe
pushes = _test_connector_catalog.pushes

RUNTIME = "https://connectors.example.test"
REST_APPS = ("adyen", "discord", "openai", "printify", "shipengine")


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", RUNTIME)


@pytest.fixture
def no_runtime(monkeypatch):
    monkeypatch.delenv("AGENTCC_CONNECTORS_RUNTIME_URL", raising=False)


def _record(app_id):
    raw = json.loads(catalog.BUNDLE_PATH.read_text())
    return next(
        p
        for p in raw["providers"]
        if p["app"] == app_id and p["id"] == "futureagi-rest"
    )


def test_the_rest_apps_are_addable_when_the_runtime_is_set(auth_client, runtime):
    body = _whole_catalog(auth_client)
    rows = {app["id"]: app for app in body["results"]}
    for app_id in REST_APPS:
        app = rows[app_id]
        assert app.get("status") != "coming_soon", app_id
        assert [p["id"] for p in app["providers"]] == ["futureagi-rest"], app_id
        (provider,) = app["providers"]
        assert provider["kind"] == "rest"
        assert provider["credential"]["kind"] in ("bearer", "api_key"), app_id
        assert provider["account_modes"] == ["agent"]
        plan = catalog.load_bundle().apps[app_id].plans["futureagi-rest"]
        assert isinstance(plan, catalog.Plan), app_id
        assert plan.url_template == f"{RUNTIME}/{app_id}/mcp"
        assert plan.url_variables == {}


def test_the_rest_apps_stay_coming_soon_without_a_runtime(auth_client, no_runtime):
    body = _whole_catalog(auth_client)
    rows = {app["id"]: app for app in body["results"]}
    for app_id in REST_APPS:
        assert rows[app_id].get("status") == "coming_soon", app_id
        assert rows[app_id]["providers"] == [], app_id
        plan = catalog.load_bundle().apps[app_id].plans["futureagi-rest"]
        assert (
            isinstance(plan, catalog.Unavailable)
            and plan.code == catalog.KIND_NOT_SERVED
        )


@pytest.mark.parametrize(
    "bad",
    [
        "ftp://connectors.example.test",
        "https://",
        "https://u:p@connectors.example.test",
        "https://c.example.test/x?a=1",
    ],
)
def test_a_runtime_url_that_is_not_a_plain_base_serves_nothing(
    auth_client, monkeypatch, bad
):
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", bad)
    plan = catalog.load_bundle().apps["discord"].plans["futureagi-rest"]
    assert (
        isinstance(plan, catalog.Unavailable) and plan.code == catalog.KIND_NOT_SERVED
    )


@pytest.mark.parametrize("app_id", REST_APPS)
def test_adding_a_rest_app_stores_the_gateway_server_config(
    auth_client, user, pushes, probe, runtime, app_id
):
    record = _record(app_id)
    tools = [t["name"] for t in record["tools"]["items"]]
    probe.listings = {
        "connectors.example.test": [
            {"name": name, "title": name, "read_only_hint": True} for name in tools
        ]
    }
    result = _ok(
        auth_client.post(
            _add(app_id), {"provider": "futureagi-rest", **_key()}, format="json"
        ),
        201,
    )["result"]
    # The listing at add goes to the runtime, with the key placed by the record.
    (call,) = probe.calls
    assert call["url"] == f"{RUNTIME}/{app_id}/mcp"
    assert call["transport"] == "http"
    part = record["auth"]["credentialParts"][0]
    assert call["auth"]["header"] == part["name"]
    # Bearer is the default prefix; any other declared prefix ("Bot ") is
    # placed in front of the key.
    prefix = part.get("prefix") or ""
    assert call["auth"]["value"] == (
        SECRET if prefix in ("", "Bearer ") else prefix + SECRET
    )
    # The pushed server: the runtime URL, the catalog ref, the key for the
    # gateway's embedded catalog to place after the record's own prefix.
    pushed = pushes[-1][1]["mcp"]["servers"][app_id]
    assert pushed["url"] == f"{RUNTIME}/{app_id}/mcp"
    assert pushed["catalog_ref"] == f"{app_id}/futureagi-rest@{record['version']}"
    assert result["catalog_ref"] == pushed["catalog_ref"]
    assert pushed["credential"]["secret"]["value"] == SECRET
    assert result["gateway_synced"] is True
    assert [t["name"] for t in result["tools"]] == tools
    assert {t["gateway_posture"] for t in result["tools"]} == {"allow"}
    assert _active(user.organization).mcp["virtual_servers"][app_id]["tools"]["include"]


def test_a_rest_provider_that_signs_people_in_is_not_served(runtime):
    plan = catalog.load_bundle().apps["google-tasks"].plans["futureagi-rest"]
    assert (
        isinstance(plan, catalog.Unavailable) and plan.code == catalog.KIND_NOT_SERVED
    )

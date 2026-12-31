"""A provider on hold holds its app only when the app has no served provider.

Gmail and Google Calendar ship FutureAGI's own REST sign-in beside Google's
preview MCP server, which the gateway does not serve. That second provider
reports the shared hold code (``microsoft_coming_soon``); it once turned both
apps into "Not available in this release" with no Connect. These tests read the
shipped catalog through the list and detail routes the Console calls.
"""

from __future__ import annotations

import pytest

from agentcc.services import connector_catalog
from agentcc.services import microsoft_connect_gate as microsoft
from agentcc.views import connector_catalog as catalog_views

pytestmark = pytest.mark.django_db

CATALOG = "/agentcc/connectors/catalog/"
GOOGLE_PAIRS = ("gmail", "google-calendar")
MICROSOFT_APPS = (
    "microsoft-excel",
    "microsoft-onedrive",
    "microsoft-outlook",
    "microsoft-sharepoint",
    "microsoft-teams",
)


@pytest.fixture(autouse=True)
def _deployment(settings, monkeypatch):
    """A hosted deployment with every connector sign-in switched on, the
    Microsoft gate open, and no platform OAuth client installed."""
    settings.AGENTCC_MCP_CATALOG_ENABLED = True
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = (
        "https://app.futureagi.test/agentcc/mcp/connect/callback"
    )
    for key in list(catalog_views.os.environ):
        if key.startswith(("AGENTCC_CONNECTOR_CLIENT_", "MANAGED_VENDOR_KEY_")):
            monkeypatch.delenv(key, raising=False)
    for name in ("AGENTCC_CONNECTOR_CLIENTS_FILE", "AGENTCC_CONNECTOR_CATALOG_PATH"):
        monkeypatch.delenv(name, raising=False)
    for flag in ("UPSTREAM_OAUTH", "APP_REGISTRATION", "K2_APPS"):
        monkeypatch.setenv(f"AGENTCC_MCP_{flag}_ENABLED", "true")
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "https://connectors.futureagi.test"
    )
    monkeypatch.setenv("MICROSOFT_CONNECT_ENABLED", "true")
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)
    connector_catalog.invalidate_catalog_cache()
    yield
    connector_catalog.invalidate_catalog_cache()


def _install_google_client(monkeypatch):
    monkeypatch.setenv(
        "AGENTCC_CONNECTOR_CLIENT_GOOGLE_ID", "1234-abc.apps.googleusercontent.com"
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_SECRET", "test-secret")


def _listed(client, app_id):
    response = client.get(CATALOG, {"q": app_id, "limit": 200})
    assert response.status_code == 200, response.content
    return next(app for app in response.json()["results"] if app["id"] == app_id)


def _detail(client, app_id):
    response = client.get(f"{CATALOG}{app_id}/")
    assert response.status_code == 200, response.content
    return response.json()["result"]


READERS = pytest.mark.parametrize("read", [_listed, _detail], ids=["list", "detail"])


def _connects(app):
    return {
        provider["id"]: provider["connect"]
        for provider in app["providers"]
        if provider.get("connect")
    }


@READERS
@pytest.mark.parametrize("gate", ["true", "false"])
@pytest.mark.parametrize("app_id", GOOGLE_PAIRS)
def test_a_held_second_provider_leaves_the_served_one_connectable(
    auth_client, monkeypatch, app_id, gate, read
):
    monkeypatch.setenv("MICROSOFT_CONNECT_ENABLED", gate)
    _install_google_client(monkeypatch)

    app = read(auth_client, app_id)

    connects = _connects(app)
    assert connects["futureagi-rest"]["served"] is True
    assert connects["futureagi-rest"]["state"] == "ready"
    assert connects["futureagi-rest"]["one_click_ready"] is True
    # The preview server itself stays refused.
    assert connects["google-mcp"]["served"] is False
    assert connects["google-mcp"]["reason"] == microsoft.CODE
    assert app.get("status") != "coming_soon"
    assert app["availability"] == "available"
    assert app["default_provider"] == "futureagi-rest"
    assert app["one_click"] is True


@READERS
@pytest.mark.parametrize("app_id", GOOGLE_PAIRS)
def test_without_a_platform_client_the_app_needs_setup_and_is_not_held(
    auth_client, app_id, read
):
    app = read(auth_client, app_id)

    assert _connects(app)["futureagi-rest"]["state"] == "registration_required"
    assert app.get("status") != "coming_soon"
    assert app["availability"] == "needs_setup"
    assert app["default_provider"] == "futureagi-rest"


@READERS
@pytest.mark.parametrize("app_id", ["google-tasks", "google-meet"])
def test_a_google_app_with_only_a_held_provider_stays_held(
    auth_client, monkeypatch, app_id, read
):
    _install_google_client(monkeypatch)

    app = read(auth_client, app_id)

    assert {c["reason"] for c in _connects(app).values()} == {microsoft.CODE}
    assert app["status"] == "coming_soon"
    assert app["availability"] == "coming_soon"
    assert app["default_provider"] is None


@READERS
@pytest.mark.parametrize("app_id", MICROSOFT_APPS)
def test_the_closed_microsoft_gate_still_holds_every_microsoft_sign_in(
    auth_client, monkeypatch, app_id, read
):
    monkeypatch.setenv("MICROSOFT_CONNECT_ENABLED", "false")
    monkeypatch.setenv(
        "AGENTCC_CONNECTOR_CLIENT_MICROSOFT_ID", "11111111-2222-4333-8444-555555555555"
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_MICROSOFT_SECRET", "test-secret")

    app = read(auth_client, app_id)

    connects = _connects(app)
    assert connects
    assert all(c["served"] is False for c in connects.values())
    assert app["status"] == "coming_soon"
    assert app["availability"] == "coming_soon"
    assert app["default_provider"] is None


def test_a_held_default_provider_gives_way_to_the_served_one(organization, monkeypatch):
    """The app's own default is never a provider nobody can connect while
    another one is served."""
    _install_google_client(monkeypatch)
    entry = connector_catalog.load_bundle().apps["gmail"]
    monkeypatch.setitem(entry.card, "default_provider", "google-mcp")

    app = connector_catalog.connect_card(organization, "gmail", [])

    assert app is not None
    assert app["default_provider"] == "futureagi-rest"
    assert app["availability"] == "available"

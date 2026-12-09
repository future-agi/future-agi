"""The Google pilot records carry what sign-in needs, and the platform client
for them comes through the one mechanism the other pre-registered apps use.

Reads the bundled catalog and the client module only; no OAuth client, secret
or provider is consulted.
"""

import pytest

from agentcc.services import connector_catalog as catalog
from agentcc.services import connector_k2 as k2
from agentcc.services import connector_oauth_clients as clients

GOOGLE_APPS = (
    "gmail",
    "google-calendar",
    "google-docs",
    "google-drive",
    "google-sheets",
    "google-slides",
)
MICROSOFT_APPS = ("microsoft-outlook", "microsoft-teams")


def _record(app_id):
    return catalog.load_bundle().providers[(app_id, k2.PROVIDER_ID)]


@pytest.mark.parametrize("app_id", GOOGLE_APPS)
def test_google_pilot_record_admits_org_and_platform_clients(app_id):
    oauth2 = _record(app_id)["auth"]["oauth2"]
    assert oauth2["clientSources"] == ["org", "platform"]


@pytest.mark.parametrize("app_id", GOOGLE_APPS)
def test_google_pilot_record_enables_connect_list_tools_and_invoke(app_id):
    enablement = _record(app_id)["x-gateway"]["connectionEnablement"]
    assert enablement == {
        "schemaVersion": 1,
        "enabled": True,
        "operations": ["connect", "list_tools", "invoke"],
    }
    assert k2.gateway_admits(_record(app_id))


@pytest.mark.parametrize("app_id", MICROSOFT_APPS)
def test_microsoft_pilot_record_stays_unenabled(app_id):
    record = _record(app_id)
    assert "connectionEnablement" not in (record.get("x-gateway") or {})
    assert not k2.gateway_admits(record)


@pytest.mark.parametrize("app_id", GOOGLE_APPS)
def test_google_pilot_apps_take_a_platform_client_from_the_file_only(app_id):
    assert app_id in clients.PREREGISTERED_PLATFORM_APPS


@pytest.mark.parametrize("app_id", MICROSOFT_APPS)
def test_microsoft_apps_are_not_preregistered_platform_apps(app_id):
    assert app_id not in clients.PREREGISTERED_PLATFORM_APPS


def test_platform_client_for_google_ignores_the_process_environment(monkeypatch):
    id_name, secret_name = clients.env_names("google")
    monkeypatch.setenv(id_name, "synthetic-google-client")
    monkeypatch.setenv(secret_name, "synthetic-secret")
    monkeypatch.delenv(clients.CLIENTS_FILE_ENV, raising=False)
    assert not clients.platform_client_installed("google", "google-docs")

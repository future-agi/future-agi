"""Google REST pilot recognition does not turn on connection enablement.

Project only the provider lookup, as in the platform-client tests. Every app
uses the same synthetic Google declaration and runtime conditions; Gmail and
Calendar are controls for the four newly supported Workspace pilots. No live
provider or OAuth client is consulted.
"""

import pytest

from agentcc.services import connector_catalog as catalog
from agentcc.services import connector_k2 as k2
from agentcc.services import mcp_upstream_oauth as oauth
from agentcc.tests import connector_k2_flow as flow

k2_settings = flow.k2_settings

GOOGLE_APPS = (
    "gmail",
    "google-calendar",
    "google-docs",
    "google-drive",
    "google-sheets",
    "google-slides",
)
RUNTIME = "https://connectors.example.test"


@pytest.fixture(params=GOOGLE_APPS)
def google_pilot(request, k2_settings, settings, monkeypatch):
    settings.AGENTCC_CONNECTORS_RUNTIME_URL = RUNTIME
    monkeypatch.delenv(k2.RUNTIME_URL_SETTING, raising=False)
    app_id = request.param
    record = {
        "app": app_id,
        "id": "futureagi-rest",
        "kind": "rest",
        "publisher": "futureagi",
        "accountModes": ["agent", "user"],
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "authorizeUrl": "https://accounts.google.com/o/oauth2/v2/auth",
                "tokenUrl": "https://oauth2.googleapis.com/token",
                "scopes": ["https://www.googleapis.com/auth/drive.file"],
                "pkce": True,
                "registration": ["preregistered"],
                "clientGroup": "google",
                "clientSources": ["org", "platform"],
            },
        },
    }
    entry = {
        "catalog_ref": f"{app_id}/futureagi-rest@1.0.0",
        "url": f"{RUNTIME}/{app_id}/mcp",
        "credential": {"mode": "per_user"},
    }
    monkeypatch.setattr(
        catalog,
        "provider_record",
        lambda candidate: record if candidate == entry else None,
    )
    return entry, record


def test_google_apps_have_a_google_pilot(google_pilot):
    entry, record = google_pilot

    declared = k2.pilot(entry)

    assert isinstance(declared, k2.Pilot)
    assert declared.app_id == record["app"]
    assert declared.client_group == "google"
    assert declared.vendor == "Google"
    assert k2.pilot(entry, provider=record) == declared


def test_google_pilots_require_the_runtime(google_pilot, settings):
    entry, record = google_pilot
    settings.AGENTCC_CONNECTORS_RUNTIME_URL = ""

    assert k2.pilot(entry, provider=record) is None


@pytest.mark.parametrize(
    "target, path, value",
    [
        ("entry", ("credential", "mode"), "shared"),
        ("entry", ("url",), "https://other.example.test/app/mcp"),
        ("record", ("id",), "other-provider"),
        ("record", ("kind",), "vendor-mcp"),
        ("record", ("publisher",), "vendor"),
        ("record", ("accountModes",), ["agent"]),
        ("record", ("auth", "kind"), "none"),
        ("record", ("auth", "oauth2", "clientGroup"), "microsoft"),
        ("record", ("auth", "oauth2", "pkce"), False),
        ("record", ("auth", "oauth2", "registration"), ["dynamic"]),
    ],
)
def test_google_pilots_keep_gmail_admission_conditions(
    google_pilot, target, path, value
):
    entry, record = google_pilot
    field = entry if target == "entry" else record
    for name in path[:-1]:
        field = field[name]
    field[path[-1]] = value

    assert k2.pilot(entry, provider=record) is None


@pytest.mark.parametrize("enablement", ["absent", "disabled"])
def test_google_pilots_are_coming_soon_until_enabled(google_pilot, enablement):
    entry, record = google_pilot
    if enablement == "disabled":
        record["x-gateway"] = {
            "connectionEnablement": {
                "schemaVersion": 1,
                "enabled": False,
                "operations": ["connect", "list_tools", "invoke"],
            }
        }

    # Both sources are admitted: only connection enablement keeps these off.
    assert record["auth"]["oauth2"]["clientSources"] == ["org", "platform"]
    assert k2.gateway_serves(entry) is False
    assert k2.coming_soon(entry) is True
    with pytest.raises(oauth.ConnectRefused) as refused:
        k2.sign_in(None, record["app"], entry)
    assert refused.value.code == k2.SIGN_IN_NOT_SERVED

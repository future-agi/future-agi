"""A catalog connector whose provider signs in, from its OAuth app to a
connected account. The provider is ``FakeVendor``; nothing reaches a network."""

import pytest
from django.test import Client

from agentcc.tests.test_managed_connector_integration import write_catalog
from agentcc.tests.test_mcp_console_server_token import gateway  # noqa: F401
from agentcc.tests.test_mcp_upstream_oauth import (  # noqa: F401
    ISSUER,
    SERVER_ID,
    SERVER_URL,
    Status,
    _callback,
    _connect,
    _settings,
    _start,
    _started,
    _user_rows,
    purges,
    vendor,
)

pytestmark = pytest.mark.django_db

APP = f"/agentcc/connectors/apps/{SERVER_ID}/"
OAUTH_APP = {
    "mode": "per_user",
    "registration": "manual",
    "client_id": "synthetic-client",
    "client_secret": "synthetic-client-value",
}


@pytest.fixture
def send(
    auth_client,
    gateway,  # noqa: F811
    vendor,  # noqa: F811
    purges,  # noqa: F811
    tmp_path,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    vendor.confidential[OAUTH_APP["client_id"]] = OAUTH_APP["client_secret"]
    vendor.auth_methods = ["client_secret_basic"]
    provider = {
        "id": "mcp",
        "version": "1.0.0",
        "kind": "vendor_mcp",
        "lifecycle": {"status": "active"},
        "transport": {"kind": "http", "url": SERVER_URL},
        "accountModes": ["agent", "user"],
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "authorizeUrl": f"{ISSUER}/authorize",
                "tokenUrl": f"{ISSUER}/token",
                "clientAuth": "basic",
                "pkce": True,
                "registration": ["preregistered"],
                "scopes": ["mcp"],
                "tokenBody": "form",
            },
        },
    }
    own = tmp_path / "catalog.json"
    write_catalog(own, [{"id": SERVER_ID, "name": "Issues", "providers": [provider]}])
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(own))

    def request(method, path, body=None):
        with django_capture_on_commit_callbacks(execute=True):
            return getattr(auth_client, method)(f"{APP}{path}/", body, format="json")

    return request


def test_a_member_signs_in_after_the_oauth_app_is_set_up(
    send,
    auth_client,
    organization,
    user,
    gateway,  # noqa: F811
    vendor,  # noqa: F811
):
    refused = send("post", "add", {})
    assert refused.status_code == 409
    assert refused.json()["code"] == "oauth_configuration_required"
    assert gateway.configs == []

    saved = send("post", "oauth", OAUTH_APP)
    assert saved.status_code == 201, saved.content
    mcp = gateway.configs[-1]["mcp"]
    assert mcp["servers"][SERVER_ID]["credential"]["mode"] == "per_user"
    own = mcp["virtual_servers"].pop(SERVER_ID)
    assert own["members"] == [SERVER_ID] and own["id"].startswith("vs_")
    default = mcp["virtual_servers"].pop("default")
    assert default["members"] == [SERVER_ID]
    assert default["access"] == {"default_for_org": True}
    assert default["id"].startswith("vs_")
    assert mcp["virtual_servers"] == {}
    assert mcp["access"]["default"] == "allow"

    back = _connect(auth_client, vendor)
    assert back.status_code == 200, back.content
    row = _user_rows(organization, user).get()
    assert row.status == Status.ACTIVE
    assert vendor.client_auths[-1] == ("token", "basic", "synthetic-client", True)


def test_a_sign_in_that_was_not_finished_can_be_tried_again(
    send,
    auth_client,
    organization,
    user,
    vendor,  # noqa: F811
):
    assert send("post", "oauth", OAUTH_APP).status_code == 201
    _started(auth_client)
    assert not _user_rows(organization, user).exists()

    assert _connect(auth_client, vendor).status_code == 200
    assert _user_rows(organization, user).get().status == Status.ACTIVE


def test_a_connector_with_an_unfinished_sign_in_can_be_removed(
    send,
    auth_client,
    organization,
    user,
    gateway,  # noqa: F811
    vendor,  # noqa: F811
):
    assert send("post", "oauth", OAUTH_APP).status_code == 201
    url, name, cookie = _started(auth_client)

    removed = send("delete", "add")
    assert removed.status_code == 200, removed.content
    mcp = gateway.configs[-1]["mcp"]
    assert SERVER_ID not in mcp["servers"] and SERVER_ID not in mcp["virtual_servers"]

    # The provider sends the browser back after the removal: nothing is stored.
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)
    assert _callback(browser, code=code, state=state, iss=ISSUER).status_code == 400
    assert not _user_rows(organization, user).exists()
    assert _start(auth_client).status_code == 404

    assert send("post", "oauth", OAUTH_APP).status_code == 201

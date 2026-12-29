"""A customer's own connector key goes into the credential vault.

The gateway is faked at its HTTP client. Key values are synthetic, and an
assertion compares them to a bool first, so a failure prints none.
"""

import json
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from structlog.testing import capture_logs

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import mcp_credentials
from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.test_managed_connector_integration import (
    _configure_test_catalog,
    write_catalog,
)
from agentcc.tests.test_mcp_console_server_token import PROBE, gateway  # noqa: F401

KEY = "synthetic-connector-value-0001"
OTHER = "synthetic-connector-value-0002"
ADD = "/agentcc/connectors/apps/tavily/add/"

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def add(auth_client, tmp_path, monkeypatch, django_capture_on_commit_callbacks):
    _configure_test_catalog(tmp_path, monkeypatch)

    def post(**body):
        body = {"provider": "tavily-key", **body}
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(ADD, body, format="json")

    return post


def _part(name, prefix="", where="header"):
    return {"in": where, "name": name, "prefix": prefix, "secret": True}


HEADERS = {
    "bearer": [_part("Authorization", "Bearer ")],
    "prefix": [_part("Authorization", "Token ")],
    "header": [_part("X-Tool-Key")],
    "parts": [_part("X-Tool-Key"), _part("X-Tool-App")],
}


@pytest.fixture
def add_header(auth_client, tmp_path, monkeypatch, django_capture_on_commit_callbacks):
    """Add an app of ``HEADERS``, whose provider takes its key in headers."""
    path = _configure_test_catalog(tmp_path, monkeypatch)
    provider = {
        "id": "key",
        "version": "1.0.0",
        "kind": "vendor_mcp",
        "transport": {"kind": "http", "url": "https://tools.example.com/mcp"},
        "lifecycle": {"status": "active"},
    }
    apps = [
        {
            "id": app,
            "name": app,
            "providers": [
                {**provider, "auth": {"kind": "api_key", "credentialParts": parts}}
            ],
        }
        for app, parts in HEADERS.items()
    ]
    write_catalog(path, apps)

    def post(app, **body):
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(
                f"/agentcc/connectors/apps/{app}/add/",
                {"provider": "key", **body},
                format="json",
            )

    return post


@pytest.fixture
def remove(auth_client, django_capture_on_commit_callbacks):
    def delete():
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.delete(ADD)

    return delete


def _stored(user):
    """Every config version of the organization, as text."""
    versions = AgentccOrgConfig.no_workspace_objects.filter(
        organization=user.organization
    )
    return json.dumps(list(versions.values_list("mcp", flat=True)))


def _credentials(user):
    return AgentccMCPCredential.objects.filter(organization=user.organization)


def _pushed(gateway):  # noqa: F811
    return gateway.configs[-1]["mcp"]["servers"]["tavily"]["credential"]


def test_a_key_goes_into_the_vault_and_to_the_gateway(add, gateway, user):  # noqa: F811
    with capture_logs() as logs:
        response = add(credential={"value": KEY})
    assert response.status_code == 201, response.content
    assert response.json()["result"]["gateway_synced"] is True
    row = _credentials(user).get()
    assert (row.server_id, row.scope, row.status) == ("tavily", "shared", "active")
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True
    )
    assert active.mcp["servers"]["tavily"]["credential"] == {
        "mode": "shared",
        "credential_id": str(row.pk),
        "state": "active",
    }
    secret = _pushed(gateway)["secret"]
    assert (secret["type"], secret["in"], secret["name"]) == (
        "api_key",
        "query",
        "tavilyApiKey",
    )
    assert (secret["value"] == KEY) is True
    assert _pushed(gateway)["revision"] == row.grant_revision
    seen = _stored(user) + row.encrypted_secret + response.content.decode() + str(logs)
    assert (KEY in seen) is False


@pytest.mark.parametrize(
    ("app", "body", "sent"),
    [
        (
            "bearer",
            {"credential": {"value": KEY}},
            {"type": "bearer", "header": "Authorization", "value": KEY},
        ),
        (
            "prefix",
            {"credential": {"value": KEY}},
            {"type": "api_key", "header": "Authorization", "value": KEY},
        ),
        (
            "header",
            {"credential": {"value": KEY}},
            {"type": "api_key", "header": "X-Tool-Key", "value": KEY},
        ),
    ],
    ids=["bearer", "prefix", "header"],
)
def test_a_key_in_a_header_reaches_the_gateway(
    add_header,
    gateway,  # noqa: F811
    user,
    app,
    body,
    sent,
):
    response = add_header(app, **body)
    assert response.status_code == 201, response.content
    pushed = gateway.configs[-1]["mcp"]["servers"][app]["credential"]["secret"]
    shape = {k: v for k, v in pushed.items() if k != "value"}
    assert shape == {k: v for k, v in sent.items() if k != "value"}
    assert (pushed == sent) is True
    stored = _stored(user) + _credentials(user).get().encrypted_secret
    assert (KEY in stored) is False


TWO_KEYS = {"credential_parts": {"X-Tool-Key": KEY, "X-Tool-App": OTHER}}


def test_a_provider_with_two_keys_is_refused(
    add_header,
    auth_client,
    gateway,  # noqa: F811
    user,
    monkeypatch,
):
    refused = add_header("parts", **TWO_KEYS)
    assert refused.status_code == 409
    assert refused.json()["code"] == "connector_credential_parts_not_applied"
    assert refused.json()["result"].endswith("This is not supported yet.")

    # An app of the packaged catalog that also has a provider with one key.
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH")
    refused = auth_client.post(
        "/agentcc/connectors/apps/datadog/add/",
        {"provider": "api-and-app-key", "url_variables": {}, **TWO_KEYS},
        format="json",
    )
    assert refused.status_code == 409
    assert refused.json()["code"] == "connector_credential_parts_not_applied"
    assert refused.json()["result"].endswith(
        "Providers of datadog you can add: access-token."
    )
    assert (KEY in refused.content.decode()) is False
    assert not _credentials(user).exists()
    assert gateway.configs == []


def test_a_stored_server_with_two_keys_stays_as_it_is(
    auth_client,
    gateway,  # noqa: F811
    user,
    django_capture_on_commit_callbacks,
):
    form = {
        "type": "api_key",
        "header": "DD_API_KEY",
        "value": KEY,
        "parts": [{"in": "header", "name": "DD_APPLICATION_KEY", "value": OTHER}],
    }
    url = "https://mcp.datadoghq.com/v1/mcp"
    row = mcp_credentials.store(
        user.organization,
        "datadog",
        mcp_credentials.secret_from_form(form),
        actor=user,
        origin=mcp_credentials.origin_of(url),
    )
    server = {
        "url": url,
        "transport": "http",
        "catalog_ref": "datadog/api-and-app-key@1.0.0",
        "credential": {
            "mode": "shared",
            "credential_id": str(row.pk),
            "state": "active",
        },
    }
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={"enabled": True, "servers": {"datadog": server}},
    )
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"rate_limiting": {"enabled": True}},
            format="json",
        )
    assert response.status_code == 200, response.content
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True
    )
    assert active.version == 2
    assert active.mcp["servers"]["datadog"] == server
    pushed = gateway.configs[-1]["mcp"]["servers"]["datadog"]["credential"]["secret"]
    assert (pushed == form) is True


def test_a_server_saved_without_its_key_is_removed_and_added_with_it(
    add,
    remove,
    gateway,  # noqa: F811
    user,
):
    refused = add()
    assert refused.status_code == 400
    assert refused.json()["code"] == "connector_credential_required"
    assert "credential.value is required" in refused.json()["result"]

    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {
                "tavily": {
                    "url": "https://mcp.tavily.com/mcp/",
                    "transport": "http",
                    "catalog_ref": "tavily/tavily-key@1.0.0",
                    "credential": {"mode": "shared", "state": "needs_reauth"},
                }
            },
        },
    )
    blocked = add(credential={"value": KEY})
    assert blocked.status_code == 409
    assert "remove it to add it" in blocked.json()["result"]
    assert remove().status_code == 200
    assert add(credential={"value": KEY}).status_code == 201
    assert (_pushed(gateway)["secret"]["value"] == KEY) is True


@pytest.mark.parametrize(
    ("answer", "status", "code", "says"),
    [
        (
            {"ok": False, "error": "auth_required"},
            400,
            "connector_credential_rejected",
            "the provider refused the credential",
        ),
        (
            {"ok": False, "error": "timeout"},
            502,
            "connector_tool_listing_failed",
            "could not list the provider's tools (timeout)",
        ),
        (
            GatewayClientError("timed out"),
            502,
            "gateway_unreachable",
            "The gateway could not list the provider's tools",
        ),
    ],
    ids=["wrong key", "provider does not answer", "gateway does not answer"],
)
def test_a_provider_that_lists_no_tools_saves_nothing(
    add,
    gateway,  # noqa: F811
    user,
    answer,
    status,
    code,
    says,
):
    with patch(PROBE, side_effect=[answer]):
        response = add(credential={"value": KEY})
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert says in response.json()["result"]
    assert response.json()["result"].endswith("Nothing was saved.")
    assert (KEY in response.content.decode()) is False
    assert not _credentials(user).exists()
    assert gateway.configs == []


@pytest.mark.parametrize(("app", "prefix"), [("bearer", "Bearer"), ("prefix", "Token")])
def test_a_key_pasted_with_its_prefix_is_refused(
    add_header,
    gateway,  # noqa: F811
    user,
    app,
    prefix,
):
    response = add_header(app, credential={"value": f"{prefix} {KEY}"})
    assert response.status_code == 400
    assert response.json()["code"] == "connector_credential_invalid"
    assert f'Paste the key alone, without "{prefix}".' in response.json()["message"]
    assert (KEY in response.content.decode()) is False
    assert not _credentials(user).exists()
    assert gateway.configs == []


def test_a_removed_connector_takes_its_key_with_it(add, remove, gateway, user):  # noqa: F811
    add(credential={"value": KEY})
    row = _credentials(user).get()
    response = remove()
    assert response.status_code == 200, response.content
    assert response.json()["result"]["revoked_credentials"] == [str(row.pk)]
    row.refresh_from_db()
    assert row.status == "revoked"
    assert gateway.purges == [("tavily", row.grant_revision)]

    # Added again, it takes a key, and never the old one.
    refused = add()
    assert refused.status_code == 400
    assert refused.json()["code"] == "connector_credential_required"
    assert add(credential={"value": OTHER}).status_code == 201
    assert (_pushed(gateway)["secret"]["value"] == OTHER) is True
    assert (KEY in json.dumps(gateway.configs[1:])) is False


def test_a_changed_address_never_gets_the_key(
    add,
    auth_client,
    gateway,  # noqa: F811
    user,
    django_capture_on_commit_callbacks,
):
    add(credential={"value": KEY})
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            "/agentcc/gateways/default/update-mcp-server/",
            {"server_id": "tavily", "config": {"url": "https://other.example.com/mcp"}},
            format="json",
        )
    assert response.status_code == 400, response.content
    assert len(gateway.configs) == 1
    server = gateway.configs[0]["mcp"]["servers"]["tavily"]
    assert server["url"].startswith("https://mcp.tavily.com/")


def test_a_second_add_changes_nothing(add, gateway, user):  # noqa: F811
    add(credential={"value": KEY})
    before = _credentials(user).get()
    assert add(credential={"value": OTHER}).status_code == 409
    after = _credentials(user).get()
    assert (after.version, after.status) == (before.version, "active")
    assert (after.encrypted_secret == before.encrypted_secret) is True


def _nothing_is_kept(response, gateway, user):  # noqa: F811
    assert response.status_code == 400, response.content
    assert (KEY in response.content.decode()) is False
    assert not _credentials(user).exists()
    assert "tavily" not in _stored(user)
    assert gateway.configs == []


def test_a_refused_config_keeps_no_key(add, gateway, user):  # noqa: F811
    with patch(
        "agentcc.services.config_push.validate_org_config",
        side_effect=OrgConfigRejected("no"),
    ):
        response = add(credential={"value": KEY})
    _nothing_is_kept(response, gateway, user)


def test_without_an_encryption_key_nothing_is_saved(
    add,
    gateway,  # noqa: F811
    user,
    settings,
    monkeypatch,
):
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    settings.ENV_TYPE = "production"
    settings.INTEGRATION_ENCRYPTION_KEY = ""
    _nothing_is_kept(add(credential={"value": KEY}), gateway, user)


def test_the_command_moves_a_key_a_config_still_holds(
    gateway,  # noqa: F811
    user,
    django_capture_on_commit_callbacks,
):
    held = {"type": "api_key", "in": "query", "name": "tavilyApiKey", "value": KEY}
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {
                "tavily": {
                    "url": "https://mcp.tavily.com/mcp/",
                    "credential": {
                        "mode": "shared",
                        "state": "active",
                        "secret": held,
                    },
                }
            },
        },
    )
    out = StringIO()
    with django_capture_on_commit_callbacks(execute=True):
        call_command(
            "agentcc_mcp_migrate_secrets",
            "--apply",
            org=str(user.organization_id),
            stdout=out,
            stderr=out,
        )
    assert (KEY in _stored(user) + out.getvalue()) is False
    assert _credentials(user).get(status="active").server_id == "tavily"
    assert (_pushed(gateway)["secret"] == held) is True


@pytest.mark.parametrize(
    "form",
    [
        {"type": "bearer", "header": "Authorization", "value": KEY},
        {"type": "api_key", "header": "X-Tool-Key", "value": KEY},
        {"type": "api_key", "in": "query", "name": "key", "value": KEY},
        {"type": "api_key", "in": "url_variable", "name": "key", "value": KEY},
        {
            "type": "api_key",
            "header": "X-User",
            "value": KEY,
            "parts": [{"in": "header", "name": "X-Pass", "value": OTHER}],
        },
    ],
    ids=["bearer", "header", "query", "url_variable", "parts"],
)
def test_the_vault_gives_back_each_placement(form):
    assert (mcp_credentials.secret_from_form(form).push_form() == form) is True


@pytest.mark.parametrize(
    "change",
    [
        {"in": "query", "name": "key"},
        {"parts": [{"in": "query", "name": "key", "value": OTHER}]},
        {"parts": ["text"]},
        {"parts": 1},
        {"header": 1},
        {"parts": [{"in": "header", "name": "X-Pass", "value": ""}]},
    ],
)
def test_a_form_the_vault_cannot_hold_is_refused(change):
    form = {
        "type": "api_key",
        "name": "X-User",
        "value": KEY,
        "parts": [{"in": "header", "name": "X-Pass", "value": OTHER}],
        **change,
    }
    with pytest.raises(mcp_credentials.MCPCredentialError) as refused:
        mcp_credentials.secret_from_form(form)
    assert (KEY in str(refused.value)) is False

"""The console's update-mcp-server and remove-mcp-server keep tokens in the vault.

The gateway is faked at its HTTP client. Token values are synthetic, and an
assertion compares them to a bool first, so a failure prints none.
"""

import copy
import json
import threading
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from rest_framework import serializers
from structlog.testing import capture_logs

from agentcc.contracts.gateway_admin import MCPProbeResult
from agentcc.mcp_settings import masked_mcp_settings
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import enforce_mcp_write
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.gateway_client import GatewayClientError
from agentcc.views.gateway import AgentccGatewayViewSet

TOKEN = "synthetic-console-value-0001"
NEW_TOKEN = "synthetic-console-value-0002"
OTHER_KEY = "synthetic-console-value-0003"
URL = "https://tools.example.test/mcp"
MOVED_URL = "https://moved.example.test/mcp"
GATEWAY = "/agentcc/gateways/default"
COMMAND = "agentcc_mcp_migrate_secrets"
PROBE = "agentcc.services.gateway_admin.mcp_probe.probe"
SERVER = {"url": URL, "transport": "http"}
BEARER = {"type": "bearer", "token": TOKEN}


def tool_listing(*read_only, writes=(), revision="0" * 64):
    """The probe's answer for a server with these tools."""
    tools = [
        {"name": name, "read_only_hint": name in read_only, "revision": revision}
        for name in (*read_only, *writes)
    ]
    listing = {
        "ok": True,
        "latency_ms": 1,
        "tools": tools,
        "tool_count": len(tools),
        "tools_hash": "0" * 64,
        "era": "auto",
    }
    MCPProbeResult.model_validate(listing)
    return listing


class Gateway:
    """Every config the gateway got, and each removal it was asked for."""

    def __init__(self):
        self.configs, self.purges = [], []
        self.down, self.confirms = False, True
        self.probes, self.listing = [], tool_listing("search", "extract")

    def request(self, method, path, json_body=None, **kwargs):
        if self.down:
            raise GatewayClientError("gateway unavailable")
        if method == "PUT":
            self.configs.append(copy.deepcopy(json_body))
        return {}

    def probe(self, org_id, url, **kwargs):
        if self.down:
            raise GatewayClientError("gateway unavailable")
        self.probes.append({"url": url, **kwargs})
        return copy.deepcopy(self.listing)

    def purge(self, org_id, server_id, user_id, *, revision=None, disconnected=False):
        self.purges.append((server_id, revision))
        return self.confirms

    def secret(self, server_id="tools"):
        """What the last push gives the gateway to send to the server."""
        server = self.configs[-1]["mcp"]["servers"][server_id]
        auth = server.get("auth") or {}
        secret = (server.get("credential") or {}).get("secret") or {}
        return secret.get("value") or auth.get("token") or auth.get("key")


@pytest.fixture
def gateway():
    fake = Gateway()
    with (
        patch(
            "agentcc.services.gateway_client.GatewayClient._request",
            side_effect=fake.request,
        ),
        patch(
            "agentcc.services.gateway_admin.mcp_credentials.purge",
            side_effect=fake.purge,
        ),
        patch(PROBE, side_effect=fake.probe),
    ):
        yield fake


@pytest.fixture
def save(auth_client, django_capture_on_commit_callbacks):
    def post(config, server_id="tools", action="update-mcp-server"):
        body = {"server_id": server_id}
        if config is not None:
            body["config"] = config
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(f"{GATEWAY}/{action}/", body, format="json")

    return post


def _seed(user, servers):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={"enabled": True, "servers": servers},
    )


def _active(user):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )


def _entry(user, server_id="tools"):
    return _active(user).mcp["servers"][server_id]


def _credentials(user):
    return AgentccMCPCredential.objects.filter(organization=user.organization)


def _written_in_a_config(user, *values):
    """Whether a stored version, the active one or an older one, holds a value."""
    stored = json.dumps(
        list(
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=user.organization, version__gt=1
            ).values_list("mcp", flat=True)
        )
    )
    return any(value in stored for value in values)


@pytest.mark.integration
@pytest.mark.api
class TestSaveAToken:
    @pytest.mark.parametrize(
        "auth",
        [BEARER, {"type": "api_key", "header": "X-Tool-Key", "key": TOKEN}],
        ids=["bearer", "api_key"],
    )
    def test_a_new_one_goes_into_the_vault(self, save, gateway, user, auth):
        with capture_logs() as logs:
            response = save({**SERVER, "auth": auth})
        assert response.status_code == 200, response.content
        assert response.json()["result"]["gateway_synced"] is True
        row = _credentials(user).get()
        assert (row.server_id, row.scope, row.status) == ("tools", "shared", "active")
        assert _entry(user) == {
            **SERVER,
            "credential": {
                "mode": "shared",
                "credential_id": str(row.pk),
                "state": "active",
            },
        }
        assert (gateway.secret() == TOKEN) is True
        stored = json.dumps(_active(user).mcp) + row.encrypted_secret
        assert (TOKEN in stored) is False
        assert (TOKEN in response.content.decode() + str(logs)) is False

    def test_a_blank_one_keeps_the_stored_one(self, save, gateway, user):
        save({**SERVER, "auth": BEARER})
        before = _credentials(user).get()
        response = save({**SERVER, "url": f"{URL}/v2", "tools_cache_ttl_seconds": 60})
        assert response.status_code == 200, response.content
        after = _credentials(user).get()
        assert (after.pk, after.version) == (before.pk, before.version)
        assert _entry(user)["tools_cache_ttl_seconds"] == 60
        assert _entry(user)["credential"]["credential_id"] == str(before.pk)
        assert (gateway.secret() == TOKEN) is True
        assert gateway.purges == []

    def test_another_one_replaces_it_in_place(self, save, gateway, user):
        save({**SERVER, "auth": BEARER})
        before = _credentials(user).get()
        response = save({**SERVER, "auth": {"type": "bearer", "token": NEW_TOKEN}})
        assert response.status_code == 200, response.content
        after = _credentials(user).get()
        assert (after.pk, after.version) == (before.pk, before.version + 1)
        assert (gateway.secret() == NEW_TOKEN) is True
        assert gateway.purges == [("tools", before.grant_revision)]

    def test_each_one_is_pushed_with_its_own_revision(self, save, gateway, user):
        # A gateway with Redis refuses a secret without the revision.
        revisions = []
        for token in (TOKEN, NEW_TOKEN):
            save({**SERVER, "auth": {"type": "bearer", "token": token}})
            pushed = gateway.configs[-1]["mcp"]["servers"]["tools"]["credential"]
            assert pushed["revision"] == _credentials(user).get().grant_revision
            revisions.append(pushed["revision"])
        assert 0 < revisions[0] < revisions[1]

    def test_none_revokes_the_stored_one(self, save, gateway, user):
        save({**SERVER, "auth": BEARER})
        response = save({**SERVER, "auth": {"type": "none"}})
        assert response.status_code == 200, response.content
        row = _credentials(user).get()
        assert row.status == "revoked"
        assert _entry(user) == {**SERVER, "credential": {"mode": "none"}}
        assert gateway.secret() is None
        assert gateway.purges == [("tools", row.grant_revision)]

    def test_a_gateway_that_is_down_is_reported(self, save, gateway, user):
        gateway.down = True
        result = save({**SERVER, "auth": BEARER}).json()["result"]
        assert (result["config_saved"], result["gateway_synced"]) == (True, False)
        assert result["gateway_warning"]
        assert _credentials(user).get().status == "active"


@pytest.mark.integration
@pytest.mark.api
class TestATokenStoredInTheConfig:
    """One that was saved before the vault got the console's saves."""

    @pytest.mark.parametrize("sends", ["no auth", "the read back"])
    def test_a_save_without_a_new_one_moves_it(self, save, gateway, user, sends):
        other = {
            **SERVER,
            "auth": {"type": "api_key", "header": "X-K", "key": OTHER_KEY},
        }
        seeded = {"tools": {**SERVER, "auth": BEARER}, "other": other}
        _seed(user, seeded)
        config = dict(SERVER)
        if sends == "the read back":
            config = masked_mcp_settings({"servers": seeded})["servers"]["tools"]
        response = save(config)
        assert response.status_code == 200, response.content
        row = _credentials(user).get()
        assert set(_entry(user)) == {"url", "transport", "credential"}
        assert _entry(user)["credential"]["credential_id"] == str(row.pk)
        assert _written_in_a_config(user, TOKEN) is False
        assert (gateway.secret() == TOKEN) is True
        # The other server is not part of this save: it works as before.
        assert (_entry(user, "other") == other) is True
        assert (gateway.secret("other") == OTHER_KEY) is True

    def test_the_command_moves_those_nobody_saves_again(
        self, gateway, user, django_capture_on_commit_callbacks
    ):
        def command(flag):
            out = StringIO()
            try:
                with django_capture_on_commit_callbacks(execute=True):
                    call_command(COMMAND, flag, org=org, stdout=out, stderr=out)
            except (CommandError, SystemExit) as error:
                return False, out.getvalue() + str(error)
            return True, out.getvalue()

        org = str(user.organization_id)
        _seed(user, {"tools": {**SERVER, "auth": BEARER}})
        checks = [command("--check"), command("--apply"), command("--check")]
        assert [passed for passed, _ in checks] == [False, True, True]
        assert (TOKEN in str(checks)) is False
        row = _credentials(user).get()
        assert _entry(user)["credential"]["credential_id"] == str(row.pk)
        versions = AgentccOrgConfig.no_workspace_objects.filter(organization=org)
        assert (
            TOKEN in json.dumps(list(versions.values_list("mcp", flat=True)))
        ) is False
        assert (gateway.secret() == TOKEN) is True


@pytest.mark.integration
@pytest.mark.api
class TestARefusedSave:
    def _refused(self, response, user, version):
        assert response.status_code == 400, response.content
        assert (TOKEN in response.content.decode()) is False
        assert _active(user).version == version
        return json.dumps(response.json())

    def test_a_move_to_another_host_needs_the_token_again(self, save, gateway, user):
        save({**SERVER, "auth": BEARER})
        pushed = len(gateway.configs)
        text = self._refused(save({**SERVER, "url": MOVED_URL}), user, 1)
        assert "mcp.servers.tools.url" in text
        assert len(gateway.configs) == pushed
        moved = save({"url": MOVED_URL, "transport": "http", "auth": BEARER})
        assert moved.status_code == 200, moved.content
        assert _credentials(user).get().origin == "https://moved.example.test:443"
        assert (gateway.secret() == TOKEN) is True

    def test_leaves_no_credential(self, save, gateway, user):
        _seed(user, {})
        response = save({**SERVER, "auth": BEARER, "timeout_ms": -5})
        self._refused(response, user, 1)
        assert not _credentials(user).exists()
        assert gateway.configs == []

    def test_keeps_the_token_it_would_replace(self, save, gateway, user):
        save({**SERVER, "auth": BEARER})
        before = _credentials(user).get()
        new = {"type": "bearer", "token": NEW_TOKEN}
        self._refused(save({**SERVER, "auth": new, "timeout_ms": -5}), user, 1)
        after = _credentials(user).get()
        assert (after.version, after.status) == (before.version, "active")
        assert (after.encrypted_secret == before.encrypted_secret) is True
        assert gateway.purges == []

    def test_without_an_encryption_key_nothing_is_saved(
        self, save, gateway, user, settings, monkeypatch
    ):
        _seed(user, {})
        monkeypatch.setenv("ENV_TYPE", "production")
        monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
        settings.ENV_TYPE = "production"
        settings.INTEGRATION_ENCRYPTION_KEY = ""
        self._refused(save({**SERVER, "auth": BEARER}), user, 1)
        assert not _credentials(user).exists()
        assert _written_in_a_config(user, TOKEN) is False
        assert save(SERVER).status_code == 200  # no token, no key needed


@pytest.mark.integration
@pytest.mark.api
def test_a_removed_server_takes_its_credential_with_it(save, gateway, user):
    save({**SERVER, "auth": BEARER})
    response = save(None, action="remove-mcp-server")
    assert response.status_code == 200, response.content
    row = _credentials(user).get()
    assert row.status == "revoked"
    assert _active(user).mcp["servers"] == {}
    assert gateway.purges == [("tools", row.grant_revision)]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("confirmed", [True, False])
def test_a_replacement_reports_whether_the_old_token_is_gone(
    gateway, auth_client, user, confirmed
):
    def save(token):
        config = {**SERVER, "auth": {"type": "bearer", "token": token}}
        body = {"server_id": "tools", "config": config}
        return auth_client.post(f"{GATEWAY}/update-mcp-server/", body, format="json")

    save(TOKEN)
    gateway.confirms = confirmed
    result = save(NEW_TOKEN).json()["result"]
    assert (result["config_saved"], result["gateway_synced"]) == (True, confirmed)
    assert ("gateway_warning" in result) is not confirmed
    assert (gateway.secret() == NEW_TOKEN) is True
    assert _credentials(user).get().gateway_purge_pending is not confirmed


@pytest.mark.django_db(transaction=True)
def test_a_server_save_waits_for_another_console_save(gateway, user):
    view, org = AgentccGatewayViewSet(), user.organization
    _seed(user, {"stored": SERVER})
    writing, results = threading.Event(), {}

    def turn_on_the_cache(config):
        writing.set()
        other.join(1)  # the server save waits for this one, or ends
        config.cache = {**(config.cache or {}), "enabled": True}

    def add_a_server():
        def updater(config):
            servers = (config.mcp or {}).get("servers", {})
            config.mcp = {**config.mcp, "servers": {**servers, "tools": SERVER}}

        try:
            assert writing.wait(30)
            view._update_mcp_servers(org, updater, user=user, desc="Add a server")
            results["server"] = "ok"
        except Exception as error:  # recorded for the assertion message
            results["server"] = type(error).__name__
        finally:
            connection.close()

    other = threading.Thread(target=add_a_server)
    other.start()
    view._update_org_config(org, turn_on_the_cache, user=user)
    other.join(30)
    active = _active(user)
    assert results == {"server": "ok"}
    assert (active.version, active.cache["enabled"]) == (3, True)
    assert active.mcp["servers"] == {"stored": SERVER, "tools": SERVER}


@pytest.mark.django_db(transaction=True)
def test_the_command_waits_for_a_console_save(gateway, user):
    view, org = AgentccGatewayViewSet(), user.organization
    _seed(user, {"tools": {**SERVER, "auth": BEARER}})
    writing, results = threading.Event(), {}

    def turn_on_the_cache(config):
        writing.set()
        other.join(1)  # the command waits for this save, or ends
        config.cache = {**(config.cache or {}), "enabled": True}

    def migrate():
        out = StringIO()
        try:
            assert writing.wait(30)
            call_command(COMMAND, "--apply", org=str(org.pk), stdout=out, stderr=out)
            results["command"] = "ok"
        except Exception as error:  # recorded for the assertion message
            results["command"] = type(error).__name__
        finally:
            connection.close()

    other = threading.Thread(target=migrate)
    other.start()
    view._update_org_config(org, turn_on_the_cache, user=user)
    other.join(30)
    assert results == {"command": "ok"}
    active = _active(user)
    assert (active.version, active.cache["enabled"]) == (3, True)
    versions = AgentccOrgConfig.no_workspace_objects.filter(organization=org)
    stored = json.dumps(list(versions.values_list("mcp", flat=True)))
    assert (TOKEN in stored) is False
    row = _credentials(user).get(status="active")
    assert _entry(user)["credential"]["credential_id"] == str(row.pk)


@pytest.mark.integration
@pytest.mark.api
class TestATokenInTheConfigBesideOneInTheVault:
    """An older release writes a token into the config and drops the reference."""

    def _overwrite(self, user, **entry):
        active = _active(user)
        active.mcp = {**active.mcp, "servers": {"tools": {**SERVER, **entry}}}
        active.save(update_fields=["mcp"])

    def test_without_a_reference_the_config_token_is_kept(self, save, gateway, user):
        save({**SERVER, "auth": BEARER})
        self._overwrite(user, auth={"type": "bearer", "token": NEW_TOKEN})
        response = save({**SERVER, "tools_cache_ttl": "5m"})
        assert response.status_code == 200, response.content
        row = _credentials(user).get(status="active")
        assert _entry(user)["credential"]["credential_id"] == str(row.pk)
        assert "auth" not in _entry(user)
        assert (gateway.secret() == NEW_TOKEN) is True

    def test_with_a_reference_the_vault_token_is_kept(self, save, gateway, user):
        save({**SERVER, "auth": BEARER})
        reference = _entry(user)["credential"]
        old = {"type": "bearer", "token": NEW_TOKEN}
        self._overwrite(user, auth=old, credential=reference)
        response = save({**SERVER, "tools_cache_ttl": "5m"})
        assert response.status_code == 200, response.content
        assert _entry(user)["credential"] == reference
        assert "auth" not in _entry(user)
        assert (gateway.secret() == TOKEN) is True


@pytest.mark.integration
@pytest.mark.api
class TestAnOldVirtualServerEntry:
    """Stored before the slug and id rules: it must not block other servers."""

    OLD = {
        "Bad_Slug": {"id": "custom-1", "members": ["old"]},
        "ok": {"id": "custom-2", "members": ["old"]},
    }

    @pytest.fixture(autouse=True)
    def stored(self, user):
        row = _seed(user, {"old": SERVER})
        row.mcp = {**row.mcp, "virtual_servers": copy.deepcopy(self.OLD)}
        row.save(update_fields=["mcp"])

    def _virtual_servers(self, user):
        stored = _active(user).mcp["virtual_servers"]
        return {slug: entry["id"] for slug, entry in stored.items()}

    def test_another_server_can_be_saved_and_removed(self, save, gateway, user):
        ids = {"Bad_Slug": "custom-1", "ok": "custom-2"}
        saved = save({**SERVER, "auth": BEARER})
        assert saved.status_code == 200, saved.content
        assert self._virtual_servers(user) == ids
        removed = save(None, action="remove-mcp-server")
        assert removed.status_code == 200, removed.content
        assert self._virtual_servers(user) == ids

    def test_an_empty_id_gets_a_real_one_with_the_next_save(self, save, gateway, user):
        row = _active(user)
        row.mcp["virtual_servers"]["empty"] = {"id": "", "members": ["old"]}
        row.save(update_fields=["mcp"])
        saved = save({**SERVER, "auth": BEARER})
        assert saved.status_code == 200, saved.content
        ids = self._virtual_servers(user)
        assert ids.pop("empty").startswith("vs_")
        assert ids == {"Bad_Slug": "custom-1", "ok": "custom-2"}

    @pytest.mark.parametrize(
        ("change", "text"),
        [
            ({"Other_Slug": {"members": ["old"]}}, "slug must match"),
            ({"Bad_Slug": {"id": "custom-9", "members": ["old"]}}, "never changes"),
            ({"new": {"id": "custom-1", "members": ["old"]}}, "never changes"),
        ],
    )
    def test_a_new_bad_slug_and_another_id_are_refused(self, user, change, text):
        stored = _active(user).mcp
        sent = {**stored, "virtual_servers": {**stored["virtual_servers"], **change}}
        with pytest.raises(serializers.ValidationError, match=text):
            enforce_mcp_write(sent, stored)


@pytest.mark.integration
@pytest.mark.api
def test_an_encrypted_token_in_the_config_moves_with_its_read_back(save, gateway, user):
    sealed = {"type": "bearer", "token": encrypt_token(TOKEN)}
    _seed(user, {"tools": {**SERVER, "auth": sealed}})
    shown = masked_mcp_settings(_active(user).mcp)["servers"]["tools"]
    response = save(shown)
    assert response.status_code == 200, response.content
    row = _credentials(user).get()
    assert _entry(user)["credential"]["credential_id"] == str(row.pk)
    assert "auth" not in _entry(user)
    assert (gateway.secret() == TOKEN) is True


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("kind", ["bearer", "oauth"])
def test_a_removed_connector_server_takes_each_persons_credential(
    save, gateway, user, kind
):
    _seed(user, {"tools": {**SERVER, "catalog_ref": "tools/official@1.0.0"}})
    row = AgentccMCPCredential.objects.create(
        organization=user.organization,
        server_id="tools",
        scope=AgentccMCPCredential.Scope.USER,
        user=user,
        kind=kind,
        encrypted_secret=encrypt_token("{}"),
        status="active",
    )
    response = save(None, action="remove-mcp-server")
    assert response.status_code == 200, response.content
    row.refresh_from_db()
    assert row.status == "revoked"
    assert _active(user).mcp["servers"] == {}

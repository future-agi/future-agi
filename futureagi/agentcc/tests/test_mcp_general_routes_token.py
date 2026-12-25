# ruff: noqa: F811 - ``gateway`` is an imported fixture
"""A token sent through update-config or POST org-configs/ goes into the vault.

The gateway is faked at its HTTP client. Token values are synthetic, and an
assertion compares them to a bool first, so a failure prints none.
"""

import json
import threading
from unittest.mock import patch

import pytest
from django.db import connection
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from agentcc.mcp_settings import MCP_CREDENTIAL_PLACEHOLDER
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import OrgConfigRejected, _mcp_payload
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.org_config_secrets import clear_mcp_secrets
from agentcc.tests.test_mcp_console_server_token import (
    BEARER,
    GATEWAY,
    MOVED_URL,
    NEW_TOKEN,
    SERVER,
    TOKEN,
    _active,
    _credentials,
    _entry,
    _seed,
    _written_in_a_config,
    gateway,  # noqa: F401
)

UPDATE = f"{GATEWAY}/update-config/"
CREATE = "/agentcc/org-configs/"
NEW_BEARER = {"type": "bearer", "token": NEW_TOKEN}
KEY = {"type": "api_key", "header": "X-Tool-Key", "key": TOKEN}
ROUTES = pytest.mark.parametrize("route", [UPDATE, CREATE], ids=["update", "create"])

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def save(auth_client, django_capture_on_commit_callbacks):
    def post(route, servers, **mcp):
        mcp = {"enabled": True, "servers": servers, **mcp}
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(route, {"mcp": mcp}, format="json")

    return post


def _person_credential(user, server_id="tools"):
    return AgentccMCPCredential.objects.create(
        organization=user.organization,
        server_id=server_id,
        user=user,
        scope=AgentccMCPCredential.Scope.USER,
        kind=AgentccMCPCredential.Kind.BEARER,
        encrypted_secret=encrypt_token("synthetic-person-value"),
        origin="https://tools.example.test:443",
    )


@ROUTES
class TestEachRoute:
    @pytest.mark.parametrize("auth", [BEARER, KEY], ids=["bearer", "api_key"])
    def test_a_new_token_goes_into_the_vault(
        self,
        save,
        gateway,
        user,
        route,
        auth,
    ):
        with capture_logs() as logs:
            response = save(route, {"tools": {**SERVER, "auth": auth}, "open": SERVER})
        assert response.status_code == 200, response.content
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
        assert _entry(user, "open") == SERVER
        assert (gateway.secret() == TOKEN) is True
        assert _written_in_a_config(user, TOKEN) is False
        assert (TOKEN in json.dumps(_active(user).mcp)) is False
        assert (TOKEN in response.content.decode() + str(logs)) is False

    def test_the_same_request_again_keeps_one_credential(
        self, save, gateway, user, route
    ):
        for _ in range(2):
            response = save(route, {"tools": {**SERVER, "auth": BEARER}})
            assert response.status_code == 200, response.content
        assert _credentials(user).get().status == "active"
        assert (gateway.secret() == TOKEN) is True

    def test_another_token_replaces_it_in_place(self, save, gateway, user, route):
        save(route, {"tools": {**SERVER, "auth": BEARER}})
        before = _credentials(user).get()
        assert save(route, {"tools": {**SERVER, "auth": NEW_BEARER}}).status_code == 200
        after = _credentials(user).get()
        assert (after.pk, after.version) == (before.pk, before.version + 1)
        assert (gateway.secret() == NEW_TOKEN) is True

    def test_two_servers_in_one_request(self, save, gateway, user, route):
        servers = {
            "tools": {**SERVER, "auth": BEARER},
            "other": {**SERVER, "auth": NEW_BEARER},
        }
        assert save(route, servers).status_code == 200
        assert _credentials(user).filter(status="active").count() == 2
        assert (gateway.secret() == TOKEN) is True
        assert (gateway.secret("other") == NEW_TOKEN) is True

    def test_a_server_read_and_sent_back_keeps_its_credential(
        self, save, gateway, user, route
    ):
        save(route, {"tools": {**SERVER, "auth": BEARER}})
        before = _credentials(user).get()
        entry = {**_entry(user), "tools_cache_ttl_seconds": 60}
        assert save(route, {"tools": entry}).status_code == 200
        after = _credentials(user).get()
        assert (after.version, after.status) == (before.version, "active")
        assert _entry(user) == entry
        assert (gateway.secret() == TOKEN) is True

    def test_none_revokes_it(self, save, gateway, user, route):
        save(route, {"tools": {**SERVER, "auth": BEARER}})
        person = _person_credential(user)
        response = save(route, {"tools": {**SERVER, "auth": {"type": "none"}}})
        assert response.status_code == 200, response.content
        assert _credentials(user).get(scope="shared").status == "revoked"
        assert _entry(user) == {**SERVER, "credential": {"mode": "none"}}
        person.refresh_from_db()
        assert person.status == "active"

    @pytest.mark.parametrize("moved", [False, True], ids=["same_url", "new_host"])
    def test_none_stored_beside_a_credential_in_use(
        self, save, gateway, user, route, moved
    ):
        save(route, {"tools": {**SERVER, "auth": BEARER}})
        config = _active(user)
        config.mcp["servers"]["tools"]["auth"] = {"type": "none"}
        config.save()
        stored = _entry(user)
        sent = {**stored, "url": MOVED_URL} if moved else stored
        assert save(route, {"tools": sent}).status_code == 200
        if moved:
            assert _credentials(user).get().status == "revoked"
            assert _entry(user)["credential"] == {"mode": "none"}
        else:
            assert _credentials(user).get().status == "active"
            assert _entry(user) == stored
            assert (gateway.secret() == TOKEN) is True

    def test_a_stored_token_sent_back_as_its_mask_stays_in_use(
        self, save, gateway, user, route
    ):
        stored = {**SERVER, "auth": BEARER}
        _seed(user, {"tools": stored})
        masked = {**SERVER, "auth": {**BEARER, "token": MCP_CREDENTIAL_PLACEHOLDER}}
        assert save(route, {"tools": masked}).status_code == 200
        assert (_entry(user) == stored) is True
        assert (gateway.secret() == TOKEN) is True

    def test_a_token_for_a_server_signed_in_over_oauth_is_refused(
        self, save, gateway, user, route
    ):
        signed_in = {
            **SERVER,
            "credential": {"mode": "shared", "kind": "oauth", "state": "active"},
        }
        _seed(user, {"tools": signed_in})
        response = save(route, {"tools": {**signed_in, "auth": BEARER}})
        assert response.status_code == 400
        assert "signed in over OAuth" in response.content.decode()
        assert (TOKEN in response.content.decode()) is False
        assert _entry(user) == signed_in
        assert not _credentials(user).exists()

    def test_a_save_that_fails_later_leaves_the_vault_as_it_was(
        self, save, gateway, user, route
    ):
        view = "gateway" if route == UPDATE else "org_config"
        _seed(user, {})
        with patch(
            f"agentcc.views.{view}.validate_org_config",
            side_effect=OrgConfigRejected("refused for the test"),
        ):
            response = save(route, {"tools": {**SERVER, "auth": BEARER}})
        assert response.status_code == 400
        assert (TOKEN in response.content.decode()) is False
        assert _active(user).version == 1
        assert not _credentials(user).exists()

    def test_without_an_encryption_key_a_token_is_refused(
        self, save, gateway, user, route, settings, monkeypatch
    ):
        _seed(user, {})
        monkeypatch.setenv("ENV_TYPE", "production")
        monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
        settings.ENV_TYPE = "production"
        settings.INTEGRATION_ENCRYPTION_KEY = ""
        response = save(route, {"tools": {**SERVER, "auth": BEARER}})
        assert response.status_code == 400, response.content
        assert (TOKEN in response.content.decode()) is False
        assert _active(user).version == 1
        assert not _credentials(user).exists()
        assert save(route, {"tools": SERVER}).status_code == 200

    def test_a_new_host_needs_the_token_again(self, save, gateway, user, route):
        save(route, {"tools": {**SERVER, "auth": BEARER}})
        before = _active(user)
        response = save(route, {"tools": {**_entry(user), "url": MOVED_URL}})
        assert response.status_code == 400
        assert "mcp.servers.tools.url" in response.content.decode()
        assert _active(user).pk == before.pk
        moved = {**SERVER, "url": MOVED_URL, "auth": NEW_BEARER}
        assert save(route, {"tools": moved}).status_code == 200
        assert (gateway.secret() == NEW_TOKEN) is True

    def test_a_server_where_each_person_signs_in_is_sent_back_unchanged(
        self, save, gateway, user, route
    ):
        stored = {
            **SERVER,
            "auth": {"type": "none"},
            "credential": {"mode": "per_user"},
        }
        _seed(user, {"tools": stored})
        person = _person_credential(user)
        assert save(route, {"tools": stored}).status_code == 200
        assert _entry(user) == stored
        person.refresh_from_db()
        assert person.status == "active"

    def test_a_server_switched_to_personal_moves_without_its_shared_token(
        self, save, gateway, user, route
    ):
        save(route, {"tools": {**SERVER, "auth": BEARER}})
        config = _active(user)
        config.mcp["servers"]["tools"]["credential"]["mode"] = "per_user"
        config.save()
        moved = {**_entry(user), "url": MOVED_URL}
        assert save(route, {"tools": moved}).status_code == 200
        assert _entry(user) == moved
        pushed = _mcp_payload(user.organization_id, _active(user).mcp)
        assert "secret" not in pushed["servers"]["tools"]["credential"]
        assert (TOKEN in json.dumps(pushed)) is False

    @pytest.mark.parametrize("sent", ["left out", "mask"])
    @pytest.mark.parametrize("personal", ["stored", "requested"])
    @pytest.mark.parametrize("place", ["auth", "encrypted auth", "credential"])
    def test_a_personal_server_does_not_take_an_old_token_to_another_host(
        self, save, gateway, user, route, place, personal, sent
    ):
        value = encrypt_token(TOKEN) if place == "encrypted auth" else TOKEN

        def entry(url, value, mode):
            secret = {"type": "bearer", "value": value}
            if place == "credential":
                credential = {"mode": mode, **({"secret": secret} if value else {})}
                return {**SERVER, "url": url, "credential": credential}
            auth = {"auth": {"type": "bearer", "token": value}} if value else {}
            return {**SERVER, "url": url, **auth, "credential": {"mode": mode}}

        mode = "per_user" if personal == "stored" else "shared"
        _seed(user, {"tools": entry(SERVER["url"], value, mode)})
        before = _active(user).pk
        mask = MCP_CREDENTIAL_PLACEHOLDER if sent == "mask" else None
        response = save(route, {"tools": entry(MOVED_URL, mask, "per_user")})
        if route == CREATE and sent == "left out":
            # This route replaces the section, so the old token is gone.
            assert response.status_code == 200, response.content
            clear = json.dumps(clear_mcp_secrets(_active(user).mcp))
            assert MOVED_URL in clear
            assert (TOKEN in clear) is False
        else:
            assert response.status_code == 400
            assert _active(user).pk == before

    def test_a_server_signed_in_over_oauth_is_sent_back_unchanged(
        self, save, gateway, user, route
    ):
        account = AgentccMCPCredential.objects.create(
            organization=user.organization,
            server_id="tools",
            scope=AgentccMCPCredential.Scope.SHARED,
            kind=AgentccMCPCredential.Kind.OAUTH,
            encrypted_secret=encrypt_token("synthetic-account-value"),
            origin="https://tools.example.test:443",
        )
        credential = {
            "mode": "shared",
            "kind": "oauth",
            "credential_id": str(account.pk),
            "state": "active",
        }
        stored = {**SERVER, "auth": {"type": "none"}, "credential": credential}
        _seed(user, {"tools": stored})
        assert save(route, {"tools": stored}).status_code == 200
        account.refresh_from_db()
        assert account.status == "active"
        assert _entry(user) == stored

    @pytest.mark.parametrize("place", ["server", "managed"])
    def test_a_secret_in_another_place_is_refused(
        self, save, gateway, user, route, place
    ):
        _seed(user, {"tools": SERVER})
        credential = {
            "mode": "shared",
            "state": "active",
            "secret": {"type": "bearer", "value": TOKEN},
        }
        if place == "server":
            response = save(route, {"tools": {**SERVER, "credential": credential}})
        else:
            managed = {"credentials": {"fagi.search": credential}}
            response = save(route, {"tools": SERVER}, managed_tools=managed)
        assert response.status_code == 400, response.content
        assert ".secret cannot be saved in an org config" in response.content.decode()
        assert "a managed app's to /agentcc/mcp/credentials/" in str(response.json())
        assert (TOKEN in response.content.decode()) is False
        assert _active(user).version == 1


@pytest.mark.django_db(transaction=True)
@ROUTES
@pytest.mark.parametrize("confirmed", [True, False])
def test_a_replacement_reports_whether_the_old_token_is_gone(
    auth_client, gateway, user, route, confirmed
):
    def save(token):
        servers = {"tools": {**SERVER, "auth": {"type": "bearer", "token": token}}}
        body = {"mcp": {"enabled": True, "servers": servers}}
        return auth_client.post(route, body, format="json").json()["result"]

    assert save(TOKEN)["gateway_synced"] is True
    gateway.confirms = confirmed
    result = save(NEW_TOKEN)
    assert result["gateway_synced"] is confirmed
    assert ("gateway_warning" in result) is not confirmed
    assert (gateway.secret() == NEW_TOKEN) is True


class TestUpdateConfig:
    def test_a_token_over_a_stored_key_uses_only_the_token(self, save, gateway, user):
        _seed(user, {"tools": {**SERVER, "auth": {**KEY, "key": "synthetic-old"}}})
        response = save(UPDATE, {"tools": {"auth": NEW_BEARER}})
        assert response.status_code == 200, response.content
        assert set(_entry(user)) == {"url", "transport", "credential"}
        assert _credentials(user).get().kind == "bearer"
        assert (gateway.secret() == NEW_TOKEN) is True

    def test_a_key_over_a_stored_token_uses_only_the_key(self, save, gateway, user):
        _seed(user, {"tools": {**SERVER, "auth": {**BEARER, "token": "synthetic-old"}}})
        response = save(UPDATE, {"tools": {"auth": KEY}})
        assert response.status_code == 200, response.content
        assert _credentials(user).get().kind == "api_key"
        assert (gateway.secret() == TOKEN) is True

    def test_a_token_over_a_stored_credential_secret(self, save, gateway, user):
        secret = {"type": "bearer", "value": "synthetic-old"}
        credential = {"mode": "shared", "state": "active", "secret": secret}
        _seed(user, {"tools": {**SERVER, "credential": credential}})
        response = save(UPDATE, {"tools": {"auth": NEW_BEARER}})
        assert response.status_code == 200, response.content
        assert "secret" not in _entry(user)["credential"]
        assert (gateway.secret() == NEW_TOKEN) is True

    def test_another_host_with_a_new_token(self, save, gateway, user):
        save(UPDATE, {"tools": {**SERVER, "auth": BEARER}})
        moved = {"tools": {"url": MOVED_URL, "auth": NEW_BEARER}}
        assert save(UPDATE, moved).status_code == 200
        assert _credentials(user).get().origin == "https://moved.example.test:443"
        assert (gateway.secret() == NEW_TOKEN) is True

    @pytest.mark.parametrize("sent_id", [None, "vs_01M4ZEB9E0J3AADR85Z4T4428Y"])
    def test_a_token_beside_a_new_virtual_server(self, save, gateway, user, sent_id):
        team = {"members": ["tools"], **({"id": sent_id} if sent_id else {})}
        response = save(
            UPDATE,
            {"tools": {**SERVER, "auth": BEARER}},
            virtual_servers={"team": team},
        )
        if sent_id:
            assert response.status_code == 400
            assert "virtual_servers.team.id is assigned" in response.json()["result"]
            assert _credentials(user).count() == 0
        else:
            assert response.status_code == 200, response.content
            assert _active(user).mcp["virtual_servers"]["team"]["id"].startswith("vs_")
            assert _credentials(user).get().status == "active"
            assert (gateway.secret() == TOKEN) is True

    def test_a_server_the_request_does_not_name_stays(self, save, gateway, user):
        stored = {**SERVER, "auth": BEARER}
        _seed(user, {"stored": stored})
        assert (
            save(UPDATE, {"tools": {**SERVER, "auth": NEW_BEARER}}).status_code == 200
        )
        assert (_entry(user, "stored") == stored) is True
        assert (gateway.secret("stored") == TOKEN) is True

    def test_null_removes_a_server_with_its_credentials(self, save, gateway, user):
        both = {"tools": {**SERVER, "auth": BEARER}, "kept": {**SERVER, "auth": BEARER}}
        save(UPDATE, both)
        person = _person_credential(user)
        assert save(UPDATE, {"tools": None}).status_code == 200
        assert list(_active(user).mcp["servers"]) == ["kept"]
        rows = {(r.server_id, r.scope): r.status for r in _credentials(user)}
        assert rows == {
            ("tools", "shared"): "revoked",
            ("tools", person.scope): "revoked",
            ("kept", "shared"): "active",
        }

    @pytest.mark.parametrize("patch_", [{"mcp": None}, {"mcp": {"servers": None}}])
    def test_null_for_all_servers_revokes_nothing(
        self, auth_client, save, gateway, user, patch_
    ):
        save(UPDATE, {"tools": {**SERVER, "auth": BEARER}})
        auth_client.post(UPDATE, patch_, format="json")
        assert _credentials(user).get().status == "active"


class TestCreateAVersion:
    def test_one_without_the_section_can_be_rolled_back(
        self, auth_client, save, gateway, user
    ):
        save(CREATE, {"tools": {**SERVER, "auth": BEARER}, "gone": SERVER})
        before, person = _active(user), _person_credential(user)
        body = {"cache": {"enabled": False}}
        assert auth_client.post(CREATE, body, format="json").status_code == 200
        assert _active(user).pk != before.pk and not _active(user).mcp
        assert set(_credentials(user).values_list("status", flat=True)) == {"active"}

        response = auth_client.post(f"{CREATE}{before.pk}/activate/", {}, format="json")
        assert response.status_code == 200, response.content
        assert _active(user).pk == before.pk
        assert (gateway.secret() == TOKEN) is True
        person.refresh_from_db()
        assert person.status == "active"


@pytest.mark.django_db(transaction=True)
def test_a_save_through_each_route_at_once(auth_client, gateway, user):
    _seed(user, {"stored": SERVER})
    start, answers = threading.Barrier(2, timeout=30), {}

    def save(route, token):
        client = APIClient()
        client.credentials(**auth_client._credentials)
        client.force_authenticate(user=user)
        auth = {"type": "bearer", "token": token}
        body = {
            "mcp": {"enabled": True, "servers": {"tools": {**SERVER, "auth": auth}}}
        }
        try:
            start.wait()
            answers[route] = client.post(route, body, format="json").status_code
        finally:
            connection.close()

    threads = [
        threading.Thread(target=save, args=pair)
        for pair in ((UPDATE, TOKEN), (CREATE, NEW_TOKEN))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert answers == {UPDATE: 200, CREATE: 200}
    row = _credentials(user).get(status="active")
    assert _entry(user)["credential"]["credential_id"] == str(row.pk)
    assert _written_in_a_config(user, TOKEN, NEW_TOKEN) is False
    versions = AgentccOrgConfig.no_workspace_objects.filter(
        organization=user.organization, is_active=True
    )
    assert versions.count() == 1

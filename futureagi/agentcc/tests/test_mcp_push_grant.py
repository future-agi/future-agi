"""The config push states each shared credential's current grant.

The gateway stops a removed credential by the grant revision that the push
gave it. These tests read the payload at the gateway client. Credential values
are synthetic.
"""

import copy
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import config_push
from agentcc.services import mcp_credentials as vault
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.org_config_writer import (
    write_config_version,
    write_config_version_with,
)

SECRET = "test-push-not-a-real-token"
SECRET_2 = "test-push-rotated-not-a-real-token"
ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"


class Pushes(list):
    """The pushed payloads, and the fake removal call as ``purge``."""

    purge: MagicMock


@pytest.fixture
def pushes():
    client = MagicMock()
    sent = Pushes()
    client.set_org_config.side_effect = lambda org_id, payload: sent.append(
        copy.deepcopy(payload)
    )
    with (
        patch("agentcc.services.config_push.get_gateway_client", return_value=client),
        patch("agentcc.services.gateway_admin.mcp_credentials.purge") as purge,
    ):
        purge.return_value = True
        sent.purge = purge
        yield sent


@pytest.fixture
def org(user):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=1,
        is_active=True,
        mcp={
            "servers": {
                "github": {
                    "url": "https://mcp.github.example.com/mcp",
                    "transport": "http",
                }
            }
        },
    )
    return user.organization


def _create(org, user, server_id="github"):
    return vault.create(
        org, server_id, kind="bearer", value=SECRET, actor=user
    ).credential


def _active(org):
    return AgentccOrgConfig.no_workspace_objects.get(organization=org, is_active=True)


def _built(org):
    payload = config_push._build_payload(str(org.pk), _active(org))
    return payload["mcp"]["servers"]["github"]["credential"]


@pytest.mark.integration
class TestPushedGrant:
    def test_a_server_credential_carries_its_grant_revision(self, org, user, pushes):
        row = _create(org, user)
        assert row.grant_revision >= 1
        pushed = pushes[-1]["mcp"]["servers"]["github"]["credential"]
        assert pushed["revision"] == row.grant_revision
        assert pushed["secret"]
        stored = _active(org).mcp["servers"]["github"]["credential"]
        assert "revision" not in stored
        assert "secret" not in stored

    def test_a_managed_tool_credential_carries_its_grant_revision(
        self, org, user, pushes
    ):
        row = _create(org, user, "fagi.web")
        pushed = pushes[-1]["mcp"]["managed_tools"]["credentials"]["fagi.web"]
        assert pushed["revision"] == row.grant_revision >= 1

    def test_a_rotation_pushes_a_higher_revision(self, org, user, pushes):
        row = _create(org, user)
        before = row.grant_revision
        vault.rotate(row, SECRET_2, user)
        row.refresh_from_db()
        pushed = pushes[-1]["mcp"]["servers"]["github"]["credential"]
        assert pushed["revision"] == row.grant_revision > before

    def test_a_revision_in_the_stored_config_is_not_pushed(self, org, user, pushes):
        row = _create(org, user)
        config = _active(org)
        config.mcp["servers"]["github"]["credential"]["revision"] = 999
        config.save(update_fields=["mcp"])
        assert _built(org)["revision"] == row.grant_revision

    @pytest.mark.parametrize(
        ("left", "state"),
        [(timedelta(hours=1), "active"), (timedelta(hours=-1), "expired")],
    )
    def test_an_expiry_date_is_pushed_and_a_past_one_sends_no_secret(
        self, org, user, pushes, left, state
    ):
        row = _create(org, user)
        row.token_expires_at = timezone.now() + left
        row.save(update_fields=["token_expires_at"])
        pushed = _built(org)
        assert pushed["expires_at"] == row.token_expires_at.isoformat()
        assert pushed["state"] == state
        assert bool(pushed.get("secret")) is (state == "active")

    def test_a_removal_names_the_revision_that_was_pushed(self, org, user, pushes):
        row = _create(org, user)
        pushed = pushes[-1]["mcp"]["servers"]["github"]["credential"]["revision"]
        vault.revoke(row, user)
        assert pushes.purge.call_args.kwargs["revision"] == pushed
        after = pushes[-1]["mcp"]["servers"]["github"]["credential"]
        assert after["state"] == "revoked"
        assert "secret" not in after

    def test_a_managed_tool_credential_gains_only_the_revision(self, org, user, pushes):
        row = _create(org, user, "fagi.web")
        pushed = pushes[-1]["mcp"]["managed_tools"]["credentials"]["fagi.web"]
        stored = _active(org).mcp["managed_tools"]["credentials"]["fagi.web"]
        added = {key: pushed[key] for key in pushed.keys() - stored.keys()}
        assert added.pop("secret")
        assert added == {"revision": row.grant_revision}
        assert {key: pushed[key] for key in stored} == stored

    def test_an_oauth_account_is_pushed_as_it_is_stored(self, org, user, pushes):
        row = AgentccMCPCredential.objects.create(
            organization=org,
            server_id="github",
            scope="shared",
            kind="oauth",
            encrypted_secret=encrypt_token(SECRET),
            status="active",
            token_expires_at=timezone.now() - timedelta(minutes=1),
        )
        reference = {
            "mode": "shared",
            "kind": "oauth",
            "credential_id": str(row.pk),
            "state": "active",
        }
        config = _active(org)
        config.mcp["servers"]["github"]["credential"] = reference
        config.save(update_fields=["mcp"])
        assert _built(org) == reference

    def test_readding_server_with_token_after_expired_oauth_pushes_token(
        self, org, user, pushes
    ):
        row = AgentccMCPCredential.objects.create(
            organization=org,
            server_id="github",
            scope="shared",
            kind="oauth",
            encrypted_secret=encrypt_token(SECRET),
            encrypted_refresh=encrypt_token("old-refresh-token"),
            token_expires_at=timezone.now() - timedelta(minutes=5),
            expiry_alerted_at=timezone.now() - timedelta(minutes=6),
            oauth_issuer="https://issuer.example.com",
            oauth_client_id="client-1",
            oauth_resource="https://mcp.github.example.com/mcp",
            oauth_org_only=True,
            scopes=["repo"],
            status="active",
        )
        # Leave the server out in a newer version while the OAuth row remains.
        write_config_version(org, {"mcp": {"servers": {}}}, user=user)
        pushes.clear()

        # Re-add the server with a static bearer token.
        def _readd_with_token(config):
            mcp = copy.deepcopy(config.mcp or {})
            servers = dict(mcp.get("servers") or {})
            servers["github"] = vault.console_server_entry(
                org,
                "github",
                {
                    "url": "https://mcp.github.example.com/mcp",
                    "transport": "http",
                    "auth": {"type": "bearer", "token": SECRET_2},
                },
                None,
                actor=user,
            )
            mcp["servers"] = servers
            config.mcp = mcp

        with vault.vault_write():
            write_config_version_with(
                org,
                _readd_with_token,
                description="Re-add github with token",
                user=user,
            )

        row.refresh_from_db()
        assert row.kind == AgentccMCPCredential.Kind.BEARER
        assert row.token_expires_at is None
        assert row.expiry_alerted_at is None
        assert row.encrypted_refresh is None
        assert row.oauth_issuer == ""
        assert row.oauth_client_id == ""
        assert row.oauth_resource is None
        assert row.oauth_org_only is False
        assert row.scopes == []

        pushed = pushes[-1]["mcp"]["servers"]["github"]["credential"]
        assert pushed["state"] == "active"
        assert "expires_at" not in pushed
        assert pushed["secret"]["value"] == SECRET_2
        built = _built(org)
        assert built["state"] == "active"
        assert "expires_at" not in built
        assert built["secret"]["value"] == SECRET_2


@pytest.mark.integration
class TestGrantLookup:
    def test_no_secret_is_sent_without_a_revision(self, org, user, pushes):
        _create(org, user)
        with patch.object(
            vault, "with_current_lifetimes", lambda _, mcp: copy.deepcopy(mcp)
        ):
            assert "secret" not in _built(org)

    def test_a_failed_lookup_sends_nothing_and_drops_no_org(self, org, user, pushes):
        _create(org, user)
        other = Organization.objects.create(name="push grant other")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=other, version=1, is_active=True
        )
        pushes.clear()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
        with (
            patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
            patch.object(
                vault, "with_current_lifetimes", side_effect=OperationalError("down")
            ),
        ):
            assert config_push.push_org_config(str(org.pk), _active(org)) is False
            response = client.get("/agentcc/org-configs/bulk/")
        assert pushes == []
        # The sync fails as a whole. The gateway keeps every org's last config.
        assert response.status_code == 503
        assert "unbuilt_org_ids" not in response.json()

    def test_the_lookup_is_one_query_for_any_number_of_servers(self, org, user, pushes):
        def lookups():
            with CaptureQueriesContext(
                connection,
            ) as queries:
                _built(org)
            return sum(
                "agentcc_mcp_credential" in q["sql"]
                and "encrypted_secret" not in q["sql"]
                for q in queries
            )

        _create(org, user)
        assert lookups() == 1
        _create(org, user, "fagi.web")
        assert lookups() == 1


@pytest.mark.django_db(transaction=True)
def test_a_database_error_in_the_lookup_keeps_the_saved_version(org, user, pushes):
    """PostgreSQL ends the whole transaction on an error, and the save holds its
    new version in that transaction."""
    _create(org, user)
    before = _active(org).version
    pushes.clear()
    failed = []

    def fail_the_lookup(execute, sql, params, many, context):
        if "agentcc_mcp_credential" in sql and "encrypted_secret" not in sql:
            failed.append(sql)
            sql, params = "SELECT 1/0", None
        return execute(sql, params, many, context)

    client = config_push.get_gateway_client()
    with ExitStack() as stack:

        def from_the_push_on():
            # The save's own checks have read the credential: only the push fails.
            stack.enter_context(connection.execute_wrapper(fail_the_lookup))
            return client

        with patch(
            "agentcc.services.config_push.get_gateway_client",
            side_effect=from_the_push_on,
        ):
            saved, warnings = write_config_version(org, {"privacy": {"mode": "full"}})
    assert len(failed) == 1
    assert [w["code"] for w in warnings] == ["gateway_sync_failed"]
    assert pushes == []
    assert saved.version == before + 1
    assert _active(org).version == saved.version


@pytest.mark.django_db(transaction=True)
def test_a_version_the_contract_refuses_is_not_saved(org, user, pushes):
    _create(org, user)
    before = _active(org).version
    pushes.clear()
    with pytest.raises(config_push.OrgConfigRejected):
        write_config_version(org, {"budgets": {"org_limit": "inf"}})
    assert pushes == []
    assert _active(org).version == before


@pytest.mark.integration
class TestUpdateConfigApiKeyHeaderRename:
    UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"

    def test_update_config_renames_stored_api_key_header(
        self, auth_client, org, user, pushes
    ):
        row = vault.create(
            org,
            "github",
            kind="api_key",
            value=SECRET,
            header_name="X-Old",
            actor=user,
        ).credential
        pushes.clear()

        response = auth_client.post(
            self.UPDATE_CONFIG,
            {
                "mcp": {
                    "servers": {
                        "github": {"auth": {"type": "api_key", "header": "X-New"}}
                    }
                }
            },
            format="json",
        )

        assert response.status_code == 200
        assert response.json()["result"]["gateway_synced"] is True
        row.refresh_from_db()
        assert row.header_name == "X-New"
        stored = _active(org).mcp["servers"]["github"]
        assert "auth" not in stored
        pushed = pushes[-1]["mcp"]["servers"]["github"]["credential"]
        assert pushed["secret"] == {
            "type": "api_key",
            "header": "X-New",
            "value": SECRET,
        }
        assert _built(org)["secret"] == {
            "type": "api_key",
            "header": "X-New",
            "value": SECRET,
        }

    def test_update_config_refuses_header_rename_for_bearer_credential(
        self, auth_client, org, user, pushes
    ):
        _create(org, user)
        pushes.clear()

        response = auth_client.post(
            self.UPDATE_CONFIG,
            {
                "mcp": {
                    "servers": {
                        "github": {"auth": {"type": "api_key", "header": "X-New"}}
                    }
                }
            },
            format="json",
        )

        assert response.status_code == 400
        assert pushes == []

    def test_update_config_refuses_header_rename_when_origin_changes(
        self, auth_client, org, user, pushes
    ):
        row = vault.create(
            org,
            "github",
            kind="api_key",
            value=SECRET,
            header_name="X-Old",
            actor=user,
        ).credential
        pushes.clear()

        response = auth_client.post(
            self.UPDATE_CONFIG,
            {
                "mcp": {
                    "servers": {
                        "github": {
                            "url": "https://other.example.com/mcp",
                            "auth": {"type": "api_key", "header": "X-New"},
                        }
                    }
                }
            },
            format="json",
        )

        assert response.status_code == 400
        row.refresh_from_db()
        assert row.header_name == "X-Old"
        assert pushes == []

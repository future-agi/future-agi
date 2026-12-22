"""Upgrade-safety tests for MCP OAuth connection lifecycle (OME-2325 / #9038).

Verifies:
- DB-backed ``MCPConnection.oauth_generation`` and ``oauth_disabled_at`` survive
  Redis flushes / standalone container restarts (``cache.clear()``).
- Pre-upgrade unbound legacy Fernet tokens and SDK cache records without new
  fields remain readable and refresh cleanly.
- Migration ``0007_cleanup_inactive_mcp_oauth_tokens`` scrubs stored tokens on
  pre-existing inactive/deleted connections (preventing revival on re-enable),
  backfills unambiguous NULL-workspace rows, and is idempotent on re-run.
- Legacy NULL-workspace rows that cannot be backfilled due to unique-constraint
  collisions are skipped without IntegrityError and refused cleanly on refresh.
- ``makemigrations mcp_server --check --dry-run`` exits cleanly with one leaf.
"""

from __future__ import annotations

import importlib
import time
from datetime import timedelta

import pytest
from django.apps import apps
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from mcp_server.models import MCPOAuthClient
from mcp_server.models.connection import MCPConnection
from mcp_server.oauth_provider import ACCESS_PREFIX, FutureAGIOAuthProvider
from mcp_server.oauth_revocation import (
    connection_disabled_since,
    connection_generation_matches,
    connection_is_usable,
    ensure_connection_generation,
    invalidate_connections_for_api_key,
)
from mcp_server.oauth_utils import (
    decrypt_oauth_token,
    generate_oauth_token,
    generate_refresh_token,
    hash_client_secret,
)
from mcp_server.views.oauth import MCPOAuthTokenView

migration_0007 = importlib.import_module(
    "mcp_server.migrations.0007_cleanup_inactive_mcp_oauth_tokens"
)


def _create_legacy_client() -> tuple[MCPOAuthClient, str]:
    secret = "upgrade-compat-secret-value"
    client = MCPOAuthClient.objects.create(
        client_id=f"upgrade-client-{int(time.time() * 1000000)}",
        client_secret_hash=hash_client_secret(secret),
        name="Upgrade Compat Client",
        redirect_uris=["https://client.example.com/callback"],
    )
    return client, secret


def _post_refresh(client: MCPOAuthClient, secret: str, refresh_token: str):
    factory = APIRequestFactory()
    request = factory.post(
        "/mcp/oauth/token/",
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client.client_id,
            "client_secret": secret,
        },
        format="json",
        REMOTE_ADDR="198.51.100.77",
    )
    return MCPOAuthTokenView.as_view()(request)


@pytest.mark.django_db(databases="__all__")
def test_mcp_server_makemigrations_check_and_single_leaf():
    call_command("makemigrations", "mcp_server", "--check", "--dry-run")
    loader = MigrationLoader(connection)
    leaves = loader.graph.leaf_nodes("mcp_server")
    assert len(leaves) == 1
    assert leaves[0] == (
        "mcp_server",
        "0009_enable_observability_eval_writes_group",
    )


@pytest.mark.django_db
def test_legacy_grant_survives_cache_clear_and_disable_still_revokes_after_cache_clear(
    user, workspace
):
    client, secret = _create_legacy_client()
    conn = MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=True,
    )
    assert conn.oauth_generation == 0
    assert conn.oauth_disabled_at is None

    gen = ensure_connection_generation(conn.pk, connection=conn)
    assert gen == "0"

    access_token, expires_at = generate_oauth_token(
        user_id=str(user.id),
        org_id=str(user.organization_id),
        workspace_id=str(workspace.id),
        client_id=client.client_id,
        scope=["evaluations"],
        session_hash=user.get_session_auth_hash(),
        connection_id=conn.pk,
        connection_generation=gen,
        db_backed=True,
    )
    refresh_token = generate_refresh_token(
        user_id=str(user.id),
        org_id=str(user.organization_id),
        client_id=client.client_id,
        scope=["evaluations"],
        session_hash=user.get_session_auth_hash(),
        connection_id=conn.pk,
        connection_generation=gen,
    )
    MCPConnection.no_workspace_objects.filter(pk=conn.pk).update(
        oauth_token_encrypted=access_token,
        oauth_token_expires_at=expires_at,
        oauth_refresh_token_encrypted=refresh_token,
    )

    # Simulate standalone Redis restart / LRU eviction.
    cache.clear()

    assert connection_is_usable(
        user,
        user.organization,
        workspace,
        connection_id=conn.pk,
        require_row=True,
        expected_db_token=access_token,
        expected_generation=gen,
        require_generation=True,
    )

    refreshed = _post_refresh(client, secret, refresh_token)
    assert refreshed.status_code == 200, refreshed.data
    new_access = refreshed.data["access_token"]
    new_payload = decrypt_oauth_token(new_access)
    assert new_payload is not None
    assert new_payload["connection_id"] == str(conn.pk)
    assert new_payload["connection_generation"] == "0"

    # Disable and re-enable, then flush cache again: old grants must stay revoked.
    disabled_row = MCPConnection.no_workspace_objects.get(pk=conn.pk)
    disabled_row.is_active = False
    disabled_row.save(update_fields=["is_active"])
    assert disabled_row.oauth_generation == 1
    assert disabled_row.oauth_disabled_at is not None

    disabled_row.is_active = True
    disabled_row.save(update_fields=["is_active"])

    cache.clear()

    assert not connection_generation_matches(conn.pk, "0")
    assert connection_generation_matches(conn.pk, "1")
    assert not connection_is_usable(
        user,
        user.organization,
        workspace,
        connection_id=conn.pk,
        require_row=True,
        expected_db_token=new_access,
        expected_generation="0",
        require_generation=True,
    )
    revoked_refresh = _post_refresh(client, secret, refresh_token)
    assert revoked_refresh.status_code == 400
    assert revoked_refresh.data["error"] == "invalid_grant"


@pytest.mark.django_db
def test_pre_upgrade_unbound_legacy_tokens_authenticate_and_refresh(user, workspace):
    client, secret = _create_legacy_client()
    conn = MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=True,
    )
    # Pre-#9038 token shape: no connection_id, connection_generation, or api_key_id.
    old_access, expires_at = generate_oauth_token(
        user_id=str(user.id),
        org_id=str(user.organization_id),
        workspace_id=str(workspace.id),
        client_id=client.client_id,
        scope=["evaluations"],
        session_hash=user.get_session_auth_hash(),
    )
    old_refresh = generate_refresh_token(
        user_id=str(user.id),
        org_id=str(user.organization_id),
        client_id=client.client_id,
        scope=["evaluations"],
        session_hash=user.get_session_auth_hash(),
    )
    old_payload = decrypt_oauth_token(old_access)
    assert old_payload is not None
    assert "connection_id" not in old_payload
    assert "connection_generation" not in old_payload

    MCPConnection.no_workspace_objects.filter(pk=conn.pk).update(
        oauth_token_encrypted=old_access,
        oauth_token_expires_at=expires_at,
        oauth_refresh_token_encrypted=old_refresh,
    )

    assert connection_is_usable(
        user,
        user.organization,
        workspace,
        require_row=False,
    )

    resp = _post_refresh(client, secret, old_refresh)
    assert resp.status_code == 200, resp.data
    new_access = resp.data["access_token"]
    new_payload = decrypt_oauth_token(new_access)
    assert new_payload is not None
    assert new_payload["connection_id"] == str(conn.pk)
    assert new_payload["connection_generation"] == "0"

    # The freshly bound token must also survive a Redis flush.
    cache.clear()
    assert connection_is_usable(
        user,
        user.organization,
        workspace,
        connection_id=conn.pk,
        require_row=True,
        expected_db_token=new_access,
        expected_generation="0",
        require_generation=True,
    )


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_pre_upgrade_sdk_cache_record_without_new_fields_authenticates(
    user, workspace
):
    from asgiref.sync import sync_to_async

    await sync_to_async(MCPConnection.no_workspace_objects.create)(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=True,
    )
    token_value = "pre-upgrade-sdk-access-token"
    # Legacy cache record shape before #9038 added connection_id/generation/cache_backed.
    cache.set(
        f"{ACCESS_PREFIX}{token_value}",
        {
            "token": token_value,
            "client_id": "sdk-client-legacy",
            "scopes": ["evaluations"],
            "expires_at": int(time.time()) + 600,
            "user_id": str(user.id),
            "organization_id": str(user.organization_id),
            "workspace_id": str(workspace.id),
        },
        timeout=600,
    )

    provider = FutureAGIOAuthProvider()
    loaded = await provider.load_access_token(token_value)
    assert loaded is not None
    assert loaded.token == token_value
    assert loaded.connection_id is None
    assert loaded.connection_generation is None


@pytest.mark.django_db
def test_migration_0007_scrubs_pre_existing_disabled_and_deleted_rows_idempotently(
    user, workspace
):
    client, secret = _create_legacy_client()
    disabled_conn = MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=True,
    )
    old_access, expires_at = generate_oauth_token(
        user_id=str(user.id),
        org_id=str(user.organization_id),
        workspace_id=str(workspace.id),
        client_id=client.client_id,
        scope=["evaluations"],
        session_hash=user.get_session_auth_hash(),
    )
    old_refresh = generate_refresh_token(
        user_id=str(user.id),
        org_id=str(user.organization_id),
        client_id=client.client_id,
        scope=["evaluations"],
        session_hash=user.get_session_auth_hash(),
    )
    # Bypass save() to simulate a row disabled before #9038 landed.
    MCPConnection.no_workspace_objects.filter(pk=disabled_conn.pk).update(
        is_active=False,
        oauth_token_encrypted=old_access,
        oauth_token_expires_at=expires_at,
        oauth_refresh_token_encrypted=old_refresh,
        oauth_generation=0,
        oauth_disabled_at=None,
    )

    deleted_conn = MCPConnection(
        user=user,
        organization=user.organization,
        workspace=None,
        is_active=True,
        deleted=True,
        oauth_token_encrypted="stale-access",
        oauth_token_expires_at=timezone.now() + timedelta(hours=1),
        oauth_refresh_token_encrypted="stale-refresh",
        oauth_generation=0,
        oauth_disabled_at=None,
    )
    MCPConnection.no_workspace_objects.bulk_create([deleted_conn])

    migration_0007.cleanup_inactive_and_backfill_workspaces(apps, None)

    disabled_conn.refresh_from_db()
    deleted_conn.refresh_from_db()
    assert disabled_conn.oauth_token_encrypted is None
    assert disabled_conn.oauth_refresh_token_encrypted is None
    assert disabled_conn.oauth_token_expires_at is None
    assert disabled_conn.oauth_generation == 1
    assert disabled_conn.oauth_disabled_at is not None

    assert deleted_conn.oauth_token_encrypted is None
    assert deleted_conn.oauth_refresh_token_encrypted is None
    assert deleted_conn.oauth_token_expires_at is None
    assert deleted_conn.oauth_generation == 1
    assert deleted_conn.oauth_disabled_at is not None

    # Idempotency: running the migration a second time is a no-op.
    first_disabled_at = disabled_conn.oauth_disabled_at
    migration_0007.cleanup_inactive_and_backfill_workspaces(apps, None)
    disabled_conn.refresh_from_db()
    assert disabled_conn.oauth_generation == 1
    assert disabled_conn.oauth_disabled_at == first_disabled_at

    # Re-enabling the previously disabled row must NOT revive the old refresh token.
    disabled_conn.is_active = True
    disabled_conn.save(update_fields=["is_active"])
    resp = _post_refresh(client, secret, old_refresh)
    assert resp.status_code == 400
    assert resp.data["error"] == "invalid_grant"


@pytest.mark.django_db
def test_migration_0007_backfills_null_workspace_and_handles_collisions(
    user, workspace
):
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(
        is_default=True, is_active=True
    )

    # Case A: unambiguous pre-upgrade NULL-workspace active row is backfilled
    # onto the org's active default workspace and can then refresh cleanly.
    null_conn = MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=True,
    )
    MCPConnection.no_workspace_objects.filter(pk=null_conn.pk).update(workspace=None)
    null_conn.refresh_from_db()
    assert null_conn.workspace_id is None

    migration_0007.cleanup_inactive_and_backfill_workspaces(apps, None)
    null_conn.refresh_from_db()
    assert null_conn.workspace_id == workspace.id

    client, secret = _create_legacy_client()
    backfilled_refresh = generate_refresh_token(
        user_id=str(user.id),
        org_id=str(user.organization_id),
        client_id=client.client_id,
        scope=["evaluations"],
        session_hash=user.get_session_auth_hash(),
    )
    MCPConnection.no_workspace_objects.filter(pk=null_conn.pk).update(
        oauth_refresh_token_encrypted=backfilled_refresh,
    )
    ok_resp = _post_refresh(client, secret, backfilled_refresh)
    assert ok_resp.status_code == 200, ok_resp.data
    ok_payload = decrypt_oauth_token(ok_resp.data["access_token"])
    assert ok_payload is not None
    assert ok_payload["workspace_id"] == str(workspace.id)

    # Case B: when a (user, default_workspace) row already exists, migration leaves
    # the duplicate NULL row intact without IntegrityError, and refresh cleanly
    # refuses the unbound NULL-workspace row so the client re-authorizes.
    old_refresh = generate_refresh_token(
        user_id=str(user.id),
        org_id=str(user.organization_id),
        client_id=client.client_id,
        scope=["evaluations"],
        session_hash=user.get_session_auth_hash(),
    )
    second_null_conn = MCPConnection(
        user=user,
        organization=user.organization,
        workspace=None,
        is_active=True,
        oauth_refresh_token_encrypted=old_refresh,
    )
    MCPConnection.no_workspace_objects.bulk_create([second_null_conn])

    migration_0007.cleanup_inactive_and_backfill_workspaces(apps, None)
    second_null_conn.refresh_from_db()
    assert second_null_conn.workspace_id is None

    resp = _post_refresh(client, secret, old_refresh)
    assert resp.status_code == 400
    assert resp.data["error"] == "invalid_grant"


@pytest.mark.django_db
def test_api_key_invalidation_bumps_db_generation_and_survives_cache_clear(
    user, workspace
):
    api_key = OrgApiKey.objects.create(
        name="Revoke Test Key",
        api_key="test-revoke-api-key",
        secret_key="test-revoke-secret-key",
        organization=user.organization,
        workspace=workspace,
        user=user,
    )
    conn = MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        api_key=api_key,
        is_active=True,
    )
    issued_before = timezone.now() - timedelta(seconds=5)
    assert ensure_connection_generation(conn.pk, connection=conn) == "0"

    invalidate_connections_for_api_key(api_key.pk)
    cache.clear()

    conn.refresh_from_db()
    assert conn.oauth_generation == 1
    assert conn.oauth_disabled_at is not None
    assert not connection_generation_matches(conn.pk, "0")
    assert connection_generation_matches(conn.pk, "1")
    assert connection_disabled_since(conn.pk, issued_before)

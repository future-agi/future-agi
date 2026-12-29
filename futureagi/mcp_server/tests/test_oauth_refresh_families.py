"""Tests for durable DB-backed MCP OAuth refresh-token families."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS, close_old_connections, connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from mcp_server.mcp_app import _authenticate_via_oauth, _clear_context
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.models.oauth_refresh_token import (
    MCPOAuthRefreshFamily,
    MCPOAuthRefreshToken,
)
from mcp_server.oauth_revocation import (
    invalidate_connections_for_api_key,
    revoke_mcp_oauth_grants,
)
from mcp_server.oauth_utils import (
    decrypt_oauth_token,
    generate_oauth_token,
    generate_refresh_token,
    hash_client_secret,
    hash_refresh_token,
)
from mcp_server.refresh_tokens import (
    REUSE,
    SUPERSEDED,
    refresh_family_revocation_reason,
)
from mcp_server.views.oauth import LEGACY_CODE_SESSION_PREFIX

TOKEN_URL = "/mcp/oauth/token/"
REDIRECT_URI = "https://client.example.com/callback"


@pytest.fixture(autouse=True)
def _cleanup_mcp_context():
    yield
    _clear_context()


def _create_client(client_id: str | None = None, secret: str = "family-secret"):
    cid = client_id or f"family-client-{uuid.uuid4().hex[:10]}"
    client = MCPOAuthClient.objects.create(
        client_id=cid,
        name="Refresh Family Test Client",
        client_secret_hash=hash_client_secret(secret),
        redirect_uris=[REDIRECT_URI],
        is_active=True,
    )
    return client, secret


def _exchange_code(
    user,
    workspace,
    client: MCPOAuthClient,
    secret: str,
    *,
    scope: list[str] | None = None,
    remote_addr: str = "198.51.100.10",
) -> dict:
    code_value = f"code-{uuid.uuid4().hex}"
    MCPOAuthCode.objects.create(
        code=code_value,
        client=client,
        user=user,
        organization=user.organization,
        workspace=workspace,
        redirect_uri=REDIRECT_URI,
        scope=scope if scope is not None else ["context"],
        state="state-1",
    )
    cache.set(
        f"{LEGACY_CODE_SESSION_PREFIX}{code_value}",
        user.get_session_auth_hash(),
        600,
    )
    resp = APIClient().post(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code_value,
            "client_id": client.client_id,
            "client_secret": secret,
            "redirect_uri": REDIRECT_URI,
        },
        format="json",
        REMOTE_ADDR=remote_addr,
    )
    assert resp.status_code == 200, resp.data
    return resp.data


def _post_refresh(
    client: MCPOAuthClient,
    secret: str,
    refresh_token: str,
    *,
    remote_addr: str = "198.51.100.11",
):
    return APIClient().post(
        TOKEN_URL,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client.client_id,
            "client_secret": secret,
        },
        format="json",
        REMOTE_ADDR=remote_addr,
    )


@pytest.mark.django_db
class TestMCPOAuthRefreshFamilies:
    def test_rotation_returns_working_successor_and_names_family(self, user, workspace):
        client, secret = _create_client()
        issued = _exchange_code(user, workspace, client, secret, scope=["context"])

        access1_payload = decrypt_oauth_token(issued["access_token"])
        assert access1_payload is not None
        family_id = access1_payload["refresh_family_id"]
        assert MCPOAuthRefreshFamily.objects.filter(pk=family_id).exists()

        rot1 = _post_refresh(client, secret, issued["refresh_token"])
        assert rot1.status_code == 200, rot1.data
        assert rot1.data["refresh_token"] != issued["refresh_token"]
        assert rot1.data["scope"] == "context"

        access2_payload = decrypt_oauth_token(rot1.data["access_token"])
        assert access2_payload is not None
        assert access2_payload["refresh_family_id"] == family_id

        rot2 = _post_refresh(client, secret, rot1.data["refresh_token"])
        assert rot2.status_code == 200, rot2.data
        assert rot2.data["refresh_token"] != rot1.data["refresh_token"]
        assert _authenticate_via_oauth(rot2.data["access_token"]) is not None

    def test_replaying_used_token_revokes_family_and_active_access_token_across_cache_flush(
        self, user, workspace
    ):
        client, secret = _create_client()
        issued = _exchange_code(user, workspace, client, secret, scope=["context"])
        rt1 = issued["refresh_token"]

        # Simulate Redis flush before rotation.
        cache.clear()
        rot1 = _post_refresh(client, secret, rt1)
        assert rot1.status_code == 200, rot1.data
        at2 = rot1.data["access_token"]
        rt2 = rot1.data["refresh_token"]

        assert _authenticate_via_oauth(at2) is not None

        # Simulate another Redis flush before replaying the already-used rt1.
        cache.clear()
        replay = _post_refresh(client, secret, rt1)
        assert replay.status_code == 400
        assert replay.data["error"] == "invalid_grant"

        # The entire family is now durably revoked in Postgres: both rt2 and at2
        # fail closed even after another Redis flush.
        cache.clear()
        family_id = decrypt_oauth_token(at2)["refresh_family_id"]
        family = MCPOAuthRefreshFamily.objects.get(pk=family_id)
        assert family.revoked_at is not None
        assert family.revoked_reason == REUSE

        follow_up = _post_refresh(client, secret, rt2)
        assert follow_up.status_code == 400
        assert follow_up.data["error"] == "invalid_grant"
        assert _authenticate_via_oauth(at2) is None

    def test_supersession_and_post_supersession_replay_escalation(
        self, user, workspace
    ):
        client, secret = _create_client()
        first = _exchange_code(user, workspace, client, secret, scope=["context"])
        rot1 = _post_refresh(client, secret, first["refresh_token"])
        assert rot1.status_code == 200, rot1.data
        family1_id = decrypt_oauth_token(first["access_token"])["refresh_family_id"]

        # Re-authorizing the same client supersedes family1.
        second = _exchange_code(user, workspace, client, secret, scope=["context"])
        family2_id = decrypt_oauth_token(second["access_token"])["refresh_family_id"]
        assert family2_id != family1_id

        family1 = MCPOAuthRefreshFamily.objects.get(pk=family1_id)
        assert family1.revoked_at is not None
        assert family1.revoked_reason == SUPERSEDED

        # Superseded family alone does not fail the family revocation check.
        assert (
            refresh_family_revocation_reason({"refresh_family_id": family1_id}) is None
        )

        # Presenting the unused token of the superseded family is refused
        # without escalating to REUSE.
        unused_superseded = _post_refresh(client, secret, rot1.data["refresh_token"])
        assert unused_superseded.status_code == 400
        family1.refresh_from_db()
        assert family1.revoked_reason == SUPERSEDED

        # Replaying an already-rotated token of the superseded family escalates
        # revoked_reason to REUSE, ending its access tokens immediately.
        replayed_superseded = _post_refresh(client, secret, first["refresh_token"])
        assert replayed_superseded.status_code == 400
        family1.refresh_from_db()
        assert family1.revoked_reason == REUSE
        assert (
            refresh_family_revocation_reason({"refresh_family_id": family1_id})
            == "refresh_family_revoked"
        )

        # The new family remains valid and refreshable.
        rot2 = _post_refresh(client, secret, second["refresh_token"])
        assert rot2.status_code == 200, rot2.data

    def test_deleted_family_rejects_access_token_and_pre_family_token_still_works(
        self, user, workspace
    ):
        client, secret = _create_client()
        issued = _exchange_code(user, workspace, client, secret, scope=["context"])
        at = issued["access_token"]
        family_id = decrypt_oauth_token(at)["refresh_family_id"]

        assert _authenticate_via_oauth(at) is not None
        MCPOAuthRefreshFamily.objects.filter(pk=family_id).delete()
        assert _authenticate_via_oauth(at) is None

        # Pre-family token without refresh_family_id continues to work.
        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        legacy_at, _ = generate_oauth_token(
            user_id=user.id,
            org_id=user.organization_id,
            workspace_id=str(workspace.id),
            client_id=client.client_id,
            scope=["context"],
            session_hash=user.get_session_auth_hash(),
            connection_id=conn.pk,
            connection_generation=str(conn.oauth_generation),
        )
        assert _authenticate_via_oauth(legacy_at) is not None

    def test_refresh_token_expiration_and_ttl_restart_on_rotation(
        self, user, workspace
    ):
        client, secret = _create_client()
        with override_settings(MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS=600):
            issued = _exchange_code(user, workspace, client, secret, scope=["context"])
            rt_record = MCPOAuthRefreshToken.objects.get(
                token_hash=hash_refresh_token(issued["refresh_token"])
            )
            remaining = rt_record.expires_at - timezone.now()
            assert timedelta(seconds=550) <= remaining <= timedelta(seconds=610)

            # Rotating starts a fresh lifetime for the successor.
            with override_settings(MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS=3600):
                rot = _post_refresh(client, secret, issued["refresh_token"])
                assert rot.status_code == 200, rot.data
                new_record = MCPOAuthRefreshToken.objects.get(
                    token_hash=hash_refresh_token(rot.data["refresh_token"])
                )
                assert new_record.expires_at > rt_record.expires_at

            # Backdating expiry causes the token to be refused as expired.
            MCPOAuthRefreshToken.objects.filter(pk=new_record.pk).update(
                expires_at=timezone.now() - timedelta(seconds=5)
            )
            expired = _post_refresh(client, secret, rot.data["refresh_token"])
            assert expired.status_code == 400
            assert expired.data["error"] == "invalid_grant"

    def test_client_mismatch_does_not_revoke_victims_family(self, user, workspace):
        victim, victim_secret = _create_client("victim-client", "victim-secret")
        other, other_secret = _create_client("other-client", "other-secret")
        issued = _exchange_code(user, workspace, victim, victim_secret)

        bad = _post_refresh(other, other_secret, issued["refresh_token"])
        assert bad.status_code == 400
        assert bad.data["error"] == "invalid_grant"

        good = _post_refresh(victim, victim_secret, issued["refresh_token"])
        assert good.status_code == 200, good.data

    def test_legacy_pre_family_refresh_token_is_adopted_then_enforces_replay(
        self, user, workspace
    ):
        client, secret = _create_client()
        conn = MCPConnection.no_workspace_objects.create(
            user=user,
            organization=user.organization,
            workspace=workspace,
            is_active=True,
        )
        legacy_rt = generate_refresh_token(
            user_id=user.id,
            org_id=user.organization_id,
            client_id=client.client_id,
            scope=["context"],
            session_hash=user.get_session_auth_hash(),
            connection_id=conn.pk,
            connection_generation=str(conn.oauth_generation),
        )
        MCPConnection.no_workspace_objects.filter(pk=conn.pk).update(
            oauth_refresh_token_encrypted=legacy_rt
        )

        # First refresh adopts the legacy token into a tracked family and rotates it.
        rot = _post_refresh(client, secret, legacy_rt)
        assert rot.status_code == 200, rot.data
        rt2 = rot.data["refresh_token"]
        at2 = rot.data["access_token"]
        assert rt2 != legacy_rt
        assert _authenticate_via_oauth(at2) is not None

        # Replaying the adopted legacy token triggers reuse revocation on the family.
        cache.clear()
        replay = _post_refresh(client, secret, legacy_rt)
        assert replay.status_code == 400
        assert _post_refresh(client, secret, rt2).status_code == 400
        assert _authenticate_via_oauth(at2) is None

    def test_connection_and_principal_revocation_revoke_refresh_families(
        self, user, workspace
    ):
        client, secret = _create_client()
        issued = _exchange_code(user, workspace, client, secret)
        family_id = decrypt_oauth_token(issued["access_token"])["refresh_family_id"]

        conn = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        conn.is_active = False
        conn.save(update_fields=["is_active"])

        family = MCPOAuthRefreshFamily.objects.get(pk=family_id)
        assert family.revoked_at is not None

        # Re-enable connection and issue a new family linked to an API key.
        conn.is_active = True
        api_key = OrgApiKey.no_workspace_objects.create(
            user=user, organization=user.organization, workspace=workspace, type="user"
        )
        conn.api_key = api_key
        conn.save(update_fields=["is_active", "api_key"])

        issued2 = _exchange_code(user, workspace, client, secret)
        family2_id = decrypt_oauth_token(issued2["access_token"])["refresh_family_id"]
        invalidate_connections_for_api_key(api_key.pk)
        family2 = MCPOAuthRefreshFamily.objects.get(pk=family2_id)
        assert family2.revoked_at is not None
        assert family2.revoked_reason == "api_key_revoked"

        # Principal-wide revocation also revokes active families.
        conn.api_key = None
        conn.save(update_fields=["api_key"])
        issued3 = _exchange_code(user, workspace, client, secret)
        family3_id = decrypt_oauth_token(issued3["access_token"])["refresh_family_id"]
        revoke_mcp_oauth_grants(user_id=user.id)
        family3 = MCPOAuthRefreshFamily.objects.get(pk=family3_id)
        assert family3.revoked_at is not None
        assert family3.revoked_reason == "principal_revoked"

    def test_reuse_in_one_family_leaves_other_client_family_working(
        self, user, workspace
    ):
        client_a, secret_a = _create_client("client-a", "secret-a")
        client_b, secret_b = _create_client("client-b", "secret-b")
        issued_a = _exchange_code(user, workspace, client_a, secret_a)
        issued_b = _exchange_code(user, workspace, client_b, secret_b)

        rot_a = _post_refresh(client_a, secret_a, issued_a["refresh_token"])
        assert rot_a.status_code == 200
        # Replay client_a's old token to revoke client_a's family.
        assert (
            _post_refresh(client_a, secret_a, issued_a["refresh_token"]).status_code
            == 400
        )

        # client_b's family is untouched and rotates cleanly.
        rot_b = _post_refresh(client_b, secret_b, issued_b["refresh_token"])
        assert rot_b.status_code == 200, rot_b.data

    def test_refresh_family_revocation_pins_to_primary_db(
        self, user, workspace, monkeypatch
    ):
        client, secret = _create_client()
        issued = _exchange_code(user, workspace, client, secret)
        family_id = decrypt_oauth_token(issued["access_token"])["refresh_family_id"]

        using = Mock(wraps=MCPOAuthRefreshFamily.objects.using)
        monkeypatch.setattr(MCPOAuthRefreshFamily.objects, "using", using)
        assert (
            refresh_family_revocation_reason({"refresh_family_id": family_id}) is None
        )
        using.assert_called_with(DEFAULT_DB_ALIAS)


@pytest.mark.django_db(transaction=True)
def test_concurrent_refresh_with_one_token_yields_one_success_and_revokes_family(
    user, workspace
):
    client, secret = _create_client("concurrent-client", "concurrent-secret")
    issued = _exchange_code(user, workspace, client, secret)
    token = issued["refresh_token"]

    barrier = threading.Barrier(2)
    results: list[tuple[int, dict]] = []
    lock = threading.Lock()

    def worker(addr: str):
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            resp = _post_refresh(client, secret, token, remote_addr=addr)
            with lock:
                results.append((resp.status_code, resp.data))
        finally:
            close_old_connections()

    threads = [
        threading.Thread(target=worker, args=("198.51.100.31",)),
        threading.Thread(target=worker, args=("198.51.100.32",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert len(results) == 2
    statuses = sorted(status for status, _ in results)
    assert statuses == [200, 400]

    winner_data = next(data for status, data in results if status == 200)
    # The losing concurrent attempt saw the already-used token and revoked the
    # entire family so even the winner's token cannot be reused.
    after = _post_refresh(
        client, secret, winner_data["refresh_token"], remote_addr="198.51.100.33"
    )
    assert after.status_code == 400
    assert after.data["error"] == "invalid_grant"
    assert _authenticate_via_oauth(winner_data["access_token"]) is None


@pytest.mark.django_db(transaction=True)
def test_adoption_waits_for_a_concurrent_revoke(user, workspace, monkeypatch):
    client, secret = _create_client("adoption-lock-client", "adoption-lock-secret")
    connection = MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=True,
    )
    legacy_refresh = generate_refresh_token(
        user_id=user.id,
        org_id=user.organization_id,
        client_id=client.client_id,
        scope=["context"],
        session_hash=user.get_session_auth_hash(),
        connection_id=connection.pk,
        connection_generation=str(connection.oauth_generation),
    )
    access, access_expires_at = generate_oauth_token(
        user_id=user.id,
        org_id=user.organization_id,
        workspace_id=str(workspace.id),
        client_id=client.client_id,
        scope=["context"],
        session_hash=user.get_session_auth_hash(),
        connection_id=connection.pk,
        connection_generation=str(connection.oauth_generation),
    )
    MCPConnection.no_workspace_objects.filter(pk=connection.pk).update(
        oauth_token_encrypted=access,
        oauth_token_expires_at=access_expires_at,
        oauth_refresh_token_encrypted=legacy_refresh,
    )

    holder_ready = threading.Event()
    release_holder = threading.Event()
    holder_result = {}
    renewal_result = {}
    renew_thread = None

    def hold_access_revoke(*args, **kwargs):
        holder_ready.set()
        assert release_holder.wait(timeout=10)

    monkeypatch.setattr(
        "accounts.services.credentials_since_invite._revoke_access_token",
        hold_access_revoke,
    )

    def revoke_in_thread():
        close_old_connections()
        try:
            from accounts.services.credentials_since_invite import _revoke_mcp_grant

            holder_result["revoked"] = _revoke_mcp_grant(connection.pk)
        except BaseException as exc:
            holder_result["error"] = exc
        finally:
            close_old_connections()

    def renew_in_thread():
        close_old_connections()
        try:
            renewal_result["response"] = _post_refresh(
                client, secret, legacy_refresh, remote_addr="198.51.100.41"
            )
        except BaseException as exc:
            renewal_result["error"] = exc
        finally:
            close_old_connections()

    revoke_thread = threading.Thread(target=revoke_in_thread)
    revoke_thread.start()
    try:
        assert holder_ready.wait(timeout=10), "revoke did not reach the held connection"

        renew_thread = threading.Thread(target=renew_in_thread)
        renew_thread.start()
        probe = connections[DEFAULT_DB_ALIAS].copy(
            alias=f"oauth_lock_probe_{uuid.uuid4().hex}"
        )
        saw_lock_wait = False
        try:
            deadline = time.monotonic() + 10
            with probe.cursor() as cursor:
                while time.monotonic() < deadline:
                    cursor.execute(
                        """
                        SELECT 1
                          FROM pg_stat_activity
                         WHERE datname = current_database()
                           AND wait_event_type = 'Lock'
                           AND pid <> pg_backend_pid()
                         LIMIT 1
                        """
                    )
                    if cursor.fetchone() is not None:
                        saw_lock_wait = True
                        break
                    time.sleep(0.05)
        finally:
            probe.close()

        assert saw_lock_wait, "renewal did not wait for the connection row"
    finally:
        release_holder.set()
        revoke_thread.join(timeout=15)
        if renew_thread is not None:
            renew_thread.join(timeout=15)

    assert "error" not in holder_result, holder_result.get("error")
    assert "error" not in renewal_result, renewal_result.get("error")
    assert holder_result["revoked"] is True
    response = renewal_result["response"]
    assert response.status_code == 400, response.data
    assert not MCPOAuthRefreshFamily.objects.filter(connection=connection).exists()

"""MCP OAuth tokens cannot be used or refreshed once their user or membership
is no longer active, are tied to the MCP connection they were issued for and
cannot be refreshed once it is turned off or deleted, are not issued for a
turned-off connection, /revoke still deletes them, and client registration is
limited and attributed."""

import asyncio
import time
from datetime import timedelta
from threading import Barrier, Lock

import httpx
import pytest
from asgiref.sync import ThreadSensitiveContext, async_to_sync
from django.core.cache import cache, caches
from django.db import OperationalError
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from structlog.testing import capture_logs

from accounts.models.organization_membership import OrganizationMembership
from mcp_server import oauth_provider, oauth_registration_limit
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    CLIENT_META_PREFIX,
    CLIENT_OWNER_PREFIX,
    CLIENT_TTL,
    CODE_PREFIX,
    REFRESH_PREFIX,
    FutureAGIAccessToken,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
    _record_client_owner,
)
from mcp_server.tests._oauth_fixtures import (
    consented_connection_id,
    grant_connection,
    live_oauth_token,
    remove_from_workspace,
    workspace_member,
)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _keep_test_connection(monkeypatch):
    # The account check recycles stale connections; inside a test transaction
    # that would close the test's own connection.
    monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)


@pytest.fixture
def provider():
    return FutureAGIOAuthProvider(frontend_url="https://app.example.com")


def _deactivate_user(user):
    user.is_active = False
    user.save(update_fields=["is_active"])


def _reactivate_user(user):
    user.is_active = True
    user.save(update_fields=["is_active"])


def _set_membership_active(user, active):
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=user.organization
    )
    membership.is_active = active
    membership.save(update_fields=["is_active"])


def _revoke_membership(user):
    _set_membership_active(user, False)


def _restore_membership(user):
    _set_membership_active(user, True)


def _signed_token(user):
    token, _ = live_oauth_token(
        user_id=user.id,
        org_id=user.organization_id,
        workspace_id=None,
        client_id="client-1",
        scope=["evaluations"],
    )
    return token


def _cached_token(user, token="cached-access"):
    access = FutureAGIAccessToken(
        token=token,
        client_id="client-1",
        scopes=["evaluations"],
        expires_at=int(time.time()) + 600,
        user_id=str(user.id),
        organization_id=str(user.organization_id),
    )
    cache.set(f"{ACCESS_PREFIX}{token}", access.model_dump(mode="json"), 600)
    return token


def _cached_refresh(user, token="refresh-1", workspace_id=None, connection_id=None):
    refresh = FutureAGIRefreshToken(
        token=token,
        client_id="client-1",
        scopes=["evaluations"],
        user_id=str(user.id),
        organization_id=str(user.organization_id),
        workspace_id=workspace_id,
        connection_id=connection_id,
    )
    cache.set(f"{REFRESH_PREFIX}{token}", refresh.model_dump(mode="json"), 600)
    return token


def _bound_refresh(user, workspace, token="refresh-1"):
    """A cached refresh token tied to an enabled connection."""
    connection = _set_connection(user, workspace, active=True)
    return _cached_refresh(user, token=token, connection_id=str(connection.id))


CLIENT = OAuthClientInformationFull(
    client_id="client-1", redirect_uris=["https://client.example.com/callback"]
)


@pytest.mark.django_db
class TestTokensFollowTheAccount:
    @pytest.mark.parametrize("make_token", [_signed_token, _cached_token])
    def test_active_user_and_membership_load(self, provider, user, make_token):
        loaded = async_to_sync(provider.load_access_token)(make_token(user))
        assert loaded is not None
        assert loaded.user_id == str(user.id)

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_requests_with_an_inactive_user_or_membership_are_refused(
        self, user, workspace, change
    ):
        from mcp_server.mcp_app import _authenticate_via_oauth

        token = _signed_token(user)
        assert _authenticate_via_oauth(token) is not None

        change(user)

        assert _authenticate_via_oauth(token) is None

    def test_active_user_and_membership_can_refresh(self, provider, user, workspace):
        token = _bound_refresh(user, workspace)
        refresh = async_to_sync(provider.load_refresh_token)(CLIENT, token)

        issued = async_to_sync(provider.exchange_refresh_token)(
            CLIENT, refresh, ["evaluations"]
        )

        assert issued.refresh_token != token

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_inactive_user_or_membership_cannot_refresh(
        self, provider, user, workspace, change
    ):
        token = _bound_refresh(user, workspace)
        change(user)
        refresh = async_to_sync(provider.load_refresh_token)(CLIENT, token)

        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_refresh_token)(
                CLIENT, refresh, ["evaluations"]
            )

        assert refused.value.error == "invalid_grant"
        # Nothing was minted, and the refused token was not rotated.
        assert cache.get(f"{REFRESH_PREFIX}{token}") is not None


def _set_connection(user, workspace, active):
    from mcp_server.models.connection import MCPConnection

    return MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=active,
    )


def _connection(user, workspace):
    from mcp_server.models.connection import MCPConnection

    return MCPConnection.no_workspace_objects.get(
        user=user, workspace=workspace, deleted=False
    )


def _turn_off(connection):
    # As PUT /mcp/config/ and the admin change form do: a save of the row.
    connection.is_active = False
    connection.save()


def _turn_off_connection(user, workspace):
    connection = _connection(user, workspace)
    _turn_off(connection)
    return connection


def _soft_delete_after_turning_off(connection):
    # The settings turn-off, then the admin's single-row delete, which marks
    # the row deleted.
    _turn_off(connection)
    connection.delete()


def _bulk_delete(connection):
    # The admin's bulk delete action, and the cascade from deleting a user,
    # organization or workspace: the row is removed without its save.
    type(connection).no_workspace_objects.filter(pk=connection.pk).delete()


def _bulk_turn_off(connection):
    # A queryset update, which also skips the row's save.
    type(connection).no_workspace_objects.filter(pk=connection.pk).update(
        is_active=False
    )


def _sdk_code(user, workspace, code_value, names_workspace=True, bind=True):
    """An approved code. Consent binds it to the connection it finds or makes,
    as the approve view does; ``bind=False`` leaves it unbound."""
    workspace_id = str(workspace.id) if names_workspace else None
    connection_id = (
        consented_connection_id(user.id, user.organization_id, workspace_id)
        if bind
        else None
    )
    code = FutureAGIAuthorizationCode(
        code=code_value,
        scopes=["evaluations"],
        expires_at=time.time() + 600,
        client_id=CLIENT.client_id,
        code_challenge="challenge-value",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=str(user.id),
        organization_id=str(user.organization_id),
        workspace_id=workspace_id,
        connection_id=connection_id,
    )
    cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), 600)
    return code


def _sdk_issue(provider, user, workspace, code_value, names_workspace=True):
    """Exchange an approved code, the same provider call /token makes."""
    code = _sdk_code(user, workspace, code_value, names_workspace)
    return async_to_sync(provider.exchange_authorization_code)(CLIENT, code)


def _sdk_refresh(provider, refresh_token):
    refresh = async_to_sync(provider.load_refresh_token)(CLIENT, refresh_token)
    assert refresh is not None
    return async_to_sync(provider.exchange_refresh_token)(
        CLIENT, refresh, ["evaluations"]
    )


def _assert_refresh_refused(provider, refresh_token):
    refresh = async_to_sync(provider.load_refresh_token)(CLIENT, refresh_token)
    assert refresh is not None

    with pytest.raises(TokenError) as refused:
        async_to_sync(provider.exchange_refresh_token)(CLIENT, refresh, ["evaluations"])

    # The same answer whatever the reason.
    assert (refused.value.error, refused.value.error_description) == (
        "invalid_grant",
        "refresh token is no longer valid",
    )
    # Nothing was minted, and the refused token was not rotated.
    assert cache.get(f"{REFRESH_PREFIX}{refresh_token}") is not None


@pytest.mark.django_db
class TestProviderGrantFollowsTheConnection:
    """An SDK grant is tied to the user's MCP connection when its code is
    exchanged. The refresh is refused once that connection is turned off or
    deleted, whichever way, and a turned-off connection gets no new grant."""

    @pytest.mark.parametrize("names_workspace", [False, True])
    def test_consent_then_refresh_before_first_use_works(
        self, provider, user, workspace, names_workspace
    ):
        from mcp_server.models.connection import MCPConnection

        assert not MCPConnection.no_workspace_objects.filter(user=user).exists()

        issued = _sdk_issue(provider, user, workspace, "sdk-code", names_workspace)

        # Consent created the connection, enabled, before any /mcp use.
        connection = _connection(user, workspace)
        assert connection.is_active is True
        stored = cache.get(f"{REFRESH_PREFIX}{issued.refresh_token}")
        assert stored["connection_id"] == str(connection.id)
        # Each rotated token stays tied to the same connection.
        first = _sdk_refresh(provider, issued.refresh_token)
        second = _sdk_refresh(provider, first.refresh_token)
        assert second.access_token
        stored = cache.get(f"{REFRESH_PREFIX}{second.refresh_token}")
        assert stored["connection_id"] == str(connection.id)

    def test_turned_off_connection_cannot_refresh(self, provider, user, workspace):
        issued = _sdk_issue(provider, user, workspace, "sdk-code")
        _turn_off_connection(user, workspace)

        _assert_refresh_refused(provider, issued.refresh_token)

    @pytest.mark.parametrize(
        "remove",
        [_soft_delete_after_turning_off, _bulk_delete, _bulk_turn_off],
        ids=["soft-delete", "bulk-delete", "bulk-turn-off"],
    )
    def test_removed_connection_refuses_the_refresh(
        self, provider, user, workspace, remove
    ):
        issued = _sdk_issue(provider, user, workspace, "sdk-code")
        remove(_connection(user, workspace))

        _assert_refresh_refused(provider, issued.refresh_token)

    def test_soft_deleted_but_enabled_connection_refuses_the_refresh(
        self, monkeypatch, provider, user, workspace
    ):
        from mcp_server import oauth_utils

        issued = _sdk_issue(provider, user, workspace, "sdk-code-soft-deleted")
        connection = _connection(user, workspace)
        # Marked deleted with is_active left True, as a queryset update leaves it.
        type(connection).no_workspace_objects.filter(pk=connection.pk).update(
            deleted=True
        )
        mints = []
        generate = oauth_utils.generate_oauth_token
        monkeypatch.setattr(
            oauth_utils,
            "generate_oauth_token",
            lambda *args, **kwargs: mints.append(1) or generate(*args, **kwargs),
        )

        _assert_refresh_refused(provider, issued.refresh_token)
        assert mints == []

    @pytest.mark.parametrize(
        "remove",
        [_soft_delete_after_turning_off, _bulk_delete],
        ids=["soft-delete", "bulk-delete"],
    )
    def test_old_token_stays_refused_after_a_new_consent(
        self, provider, user, workspace, remove
    ):
        old = _sdk_issue(provider, user, workspace, "sdk-code-old")
        old_connection = _connection(user, workspace)
        remove(old_connection)

        new = _sdk_issue(provider, user, workspace, "sdk-code-new")

        # The new consent made a new connection. The old grant names the one
        # that was removed and stays refused; the new grant refreshes.
        assert _connection(user, workspace).pk != old_connection.pk
        _assert_refresh_refused(provider, old.refresh_token)
        assert _sdk_refresh(provider, new.refresh_token).access_token

    @pytest.mark.parametrize(
        "remove",
        [_soft_delete_after_turning_off, _bulk_delete],
        ids=["soft-delete", "bulk-delete"],
    )
    def test_code_outstanding_when_its_connection_is_deleted_issues_nothing(
        self, provider, user, workspace, remove
    ):
        from mcp_server.models.connection import MCPConnection

        code = _sdk_code(user, workspace, "sdk-code-deleted")
        remove(_connection(user, workspace))

        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_authorization_code)(CLIENT, code)

        assert refused.value.error == "invalid_grant"
        # The code is spent and no connection was made in place of the one
        # deleted.
        assert cache.get(f"{CODE_PREFIX}{code.code}") is None
        assert not MCPConnection.no_workspace_objects.filter(user=user).exists()

    def test_code_whose_connection_is_turned_off_after_consent_issues_nothing(
        self, provider, user, workspace
    ):
        from mcp_server.models.connection import MCPConnection

        code = _sdk_code(user, workspace, "sdk-code-off-after-consent")
        assert code.connection_id is not None
        _turn_off_connection(user, workspace)

        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_authorization_code)(CLIENT, code)

        assert refused.value.error == "invalid_grant"
        assert cache.get(f"{CODE_PREFIX}{code.code}") is None
        assert MCPConnection.no_workspace_objects.filter(user=user).count() == 1
        assert _connection(user, workspace).is_active is False

    def test_code_without_a_bound_connection_issues_nothing(
        self, provider, user, workspace
    ):
        _set_connection(user, workspace, active=True)
        code = _sdk_code(user, workspace, "sdk-code-unbound", bind=False)

        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_authorization_code)(CLIENT, code)

        assert refused.value.error == "invalid_grant"
        assert cache.get(f"{CODE_PREFIX}{code.code}") is None

    def test_consent_on_a_turned_off_connection_issues_nothing(
        self, monkeypatch, provider, user, workspace
    ):
        from mcp_server.models.connection import MCPConnection

        _set_connection(user, workspace, active=False)
        code = _sdk_code(user, workspace, "sdk-code-off")
        calls = _CacheCalls(owner_key=f"{CLIENT_OWNER_PREFIX}{CLIENT.client_id}")
        monkeypatch.setattr(oauth_provider, "cache", calls.provider_cache())

        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_authorization_code)(CLIENT, code)

        assert refused.value.error == "invalid_grant"
        assert calls.token_writes == []
        # The code is spent, no second connection was made, and the
        # connection stays off.
        assert cache.get(f"{CODE_PREFIX}{code.code}") is None
        assert MCPConnection.no_workspace_objects.filter(user=user).count() == 1
        assert _connection(user, workspace).is_active is False

    def test_consent_after_turning_on_in_settings_works(
        self, provider, user, workspace
    ):
        connection = _set_connection(user, workspace, active=False)
        connection.is_active = True
        connection.save()

        issued = _sdk_issue(provider, user, workspace, "sdk-code-on")

        assert _sdk_refresh(provider, issued.refresh_token).access_token

    def test_token_issued_before_grants_were_tied_is_refused(
        self, provider, user, workspace
    ):
        # A token stored before grants named their connection has no
        # connection id, even when the user's connection is enabled.
        _set_connection(user, workspace, active=True)
        token = _cached_refresh(user, workspace_id=str(workspace.id))

        _assert_refresh_refused(provider, token)

    @pytest.mark.parametrize(
        "change",
        [
            lambda user, workspace: _deactivate_user(user),
            lambda user, workspace: _revoke_membership(user),
            _turn_off_connection,
            lambda user, workspace: _bulk_delete(_connection(user, workspace)),
        ],
        ids=["user", "membership", "connection", "deleted-connection"],
    )
    def test_refusals_are_identical_across_reasons(
        self, provider, user, workspace, change
    ):
        issued = _sdk_issue(provider, user, workspace, "sdk-code")
        change(user, workspace)

        _assert_refresh_refused(provider, issued.refresh_token)

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_sdk_code_of_a_deactivated_user_or_removed_member_issues_nothing(
        self, monkeypatch, provider, user, workspace, change
    ):
        from mcp_server.models.connection import MCPConnection

        code = _sdk_code(user, workspace, "sdk-code-inactive")
        change(user)
        calls = _CacheCalls(owner_key=f"{CLIENT_OWNER_PREFIX}{CLIENT.client_id}")
        monkeypatch.setattr(oauth_provider, "cache", calls.provider_cache())

        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_authorization_code)(CLIENT, code)

        assert refused.value.error == "invalid_grant"
        assert calls.token_writes == []
        # The code is spent, and the exchange made no connection beyond the
        # one consent made while the account was active.
        assert cache.get(f"{CODE_PREFIX}{code.code}") is None
        assert MCPConnection.no_workspace_objects.filter(user=user).count() == 1

    def test_code_exchange_after_workspace_removal_issues_nothing(
        self, provider, user, workspace
    ):
        member, own_workspace, ws_membership = workspace_member(user.organization)
        code = _sdk_code(member, own_workspace, "sdk-code-removed")
        remove_from_workspace(ws_membership)

        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_authorization_code)(CLIENT, code)

        assert refused.value.error == "invalid_grant"
        assert cache.get(f"{CODE_PREFIX}{code.code}") is None

    def test_sdk_refresh_after_workspace_removal_is_refused(
        self, provider, user, workspace
    ):
        member, own_workspace, ws_membership = workspace_member(user.organization)
        issued = _sdk_issue(provider, member, own_workspace, "sdk-code-member")
        remove_from_workspace(ws_membership)

        _assert_refresh_refused(provider, issued.refresh_token)

    def test_org_owner_without_workspace_membership_still_refreshes(
        self, provider, user, workspace
    ):
        from accounts.models.workspace import Workspace

        # The owner reaches every workspace through the organization role, not
        # a workspace membership.
        other = Workspace.objects.create(
            name="Owner-only workspace",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )

        issued = _sdk_issue(provider, user, other, "sdk-code-owner")

        assert _sdk_refresh(provider, issued.refresh_token).access_token


@pytest.mark.django_db
class TestRevokeWhileTheAccountIsInactive:
    """/revoke loads a token with load_access_token, then load_refresh_token,
    and deletes whatever loads. The calls below follow that order."""

    @pytest.mark.parametrize(
        "change, undo",
        [
            (_deactivate_user, _reactivate_user),
            (_revoke_membership, _restore_membership),
        ],
    )
    def test_revoked_refresh_token_stays_revoked_after_reactivation(
        self, provider, user, change, undo
    ):
        token = _cached_refresh(user)
        change(user)

        assert async_to_sync(provider.load_access_token)(token) is None
        loaded = async_to_sync(provider.load_refresh_token)(CLIENT, token)
        assert loaded is not None
        async_to_sync(provider.revoke_token)(loaded)
        assert cache.get(f"{REFRESH_PREFIX}{token}") is None

        undo(user)

        assert async_to_sync(provider.load_refresh_token)(CLIENT, token) is None

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_access_token_of_an_inactive_account_is_deleted(
        self, provider, user, change
    ):
        token = _cached_token(user)
        change(user)

        loaded = async_to_sync(provider.load_access_token)(token)
        assert loaded is not None
        async_to_sync(provider.revoke_token)(loaded)

        assert cache.get(f"{ACCESS_PREFIX}{token}") is None


def _synthetic_refresh():
    refresh = FutureAGIRefreshToken(
        token="refresh-9",
        client_id="client-1",
        scopes=["evaluations"],
        user_id="user-1",
        organization_id="org-1",
    )
    cache.set(f"{REFRESH_PREFIX}{refresh.token}", refresh.model_dump(mode="json"), 600)
    return refresh


class TestAccountCheckConnections:
    def test_connections_are_recycled_around_the_check(self, provider, monkeypatch):
        calls = []
        monkeypatch.setattr(
            oauth_provider, "close_old_connections", lambda: calls.append("close")
        )

        def check(user_id, organization_id):
            calls.append("check")
            return True

        def connection_check(user_id, connection_id):
            calls.append("connection")
            return True

        monkeypatch.setattr(oauth_provider, "_principal_is_active", check)
        monkeypatch.setattr(oauth_provider, "_connection_is_active", connection_check)

        async_to_sync(provider.exchange_refresh_token)(
            CLIENT, _synthetic_refresh(), ["evaluations"]
        )

        assert calls == ["close", "check", "connection", "close"]

    def test_a_database_error_is_a_server_error_and_keeps_the_token(
        self, provider, monkeypatch
    ):
        calls = []
        monkeypatch.setattr(
            oauth_provider, "close_old_connections", lambda: calls.append("close")
        )

        def check(user_id, organization_id):
            calls.append("check")
            raise OperationalError("server closed the connection unexpectedly")

        monkeypatch.setattr(oauth_provider, "_principal_is_active", check)
        refresh = _synthetic_refresh()

        with (
            capture_logs() as logs,
            pytest.raises(oauth_provider.AccountCheckUnavailable),
        ):
            async_to_sync(provider.exchange_refresh_token)(
                CLIENT, refresh, ["evaluations"]
            )

        assert calls == ["close", "check", "close"]
        assert cache.get(f"{REFRESH_PREFIX}{refresh.token}") is not None
        assert [
            (e["event"], e["log_level"])
            for e in logs
            if e["event"] == "oauth_refresh_principal_check_unavailable"
        ] == [("oauth_refresh_principal_check_unavailable", "error")]


class TestClientOwner:
    @pytest.fixture(autouse=True)
    def _connection_enabled(self, monkeypatch):
        # These codes carry synthetic ids and no database is used. Tying a
        # grant to a real connection is covered above.
        monkeypatch.setattr(
            oauth_provider, "_grant_connection", lambda *args: "connection-1"
        )

    def test_first_account_is_recorded_and_others_are_logged(self):
        _record_client_owner("client-9", "user-a", "org-a")
        with capture_logs() as logs:
            _record_client_owner("client-9", "user-b", "org-b")

        meta = cache.get(f"{CLIENT_META_PREFIX}client-9")
        owner = cache.get(f"{CLIENT_OWNER_PREFIX}client-9")
        assert meta["owner_user_id"] == "user-a"
        assert meta["owner_organization_id"] == "org-a"
        assert owner == {
            "owner_user_id": "user-a",
            "owner_organization_id": "org-a",
        }
        assert [entry["event"] for entry in logs] == [
            "oauth_client_used_by_another_account"
        ]

    async def test_concurrent_code_exchanges_keep_the_atomic_owner(
        self, monkeypatch, provider
    ):
        """Both exchanges reach the real atomic cache.add for the owner claim
        at the same moment, and exactly one of them wins it."""
        client_id = CLIENT.client_id
        meta_key = _registered_client_meta(client_id)
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        codes = [_stored_code(f"code-{user}", user) for user in ("user-a", "user-b")]
        calls = _CacheCalls(
            owner_key=owner_key, claim_barrier=Barrier(2), meta_key=meta_key
        )
        monkeypatch.setattr(oauth_provider, "cache", calls.provider_cache())

        async def exchange(code):
            # Separate ThreadSensitiveContexts model separate ASGI workers,
            # which can race against the shared production Redis cache.
            async with ThreadSensitiveContext():
                return await provider.exchange_authorization_code(CLIENT, code)

        issued = await asyncio.gather(*(exchange(code) for code in codes))

        owner = cache.get(owner_key)
        meta = cache.get(meta_key)
        # Every claim went through the intercepted add, exactly one stored the
        # owner key, and every code was consumed by exactly one DEL.
        calls.assert_claims(2, owner_set=owner is not None)
        calls.assert_owner_writes(owner, meta_writes=2)
        calls.assert_code_deletes(codes, consumed=2)
        assert len(issued) == 2
        assert owner["owner_user_id"] in {"user-a", "user-b"}
        assert owner["owner_organization_id"] == f"org-{owner['owner_user_id']}"
        assert meta["owner_user_id"] == owner["owner_user_id"]
        assert meta["owner_organization_id"] == owner["owner_organization_id"]

    @pytest.mark.parametrize("failure", ["claim", "metadata"])
    async def test_owner_storage_failure_leaves_code_retryable(
        self, monkeypatch, provider, failure
    ):
        client_id = CLIENT.client_id
        meta_key = _registered_client_meta(client_id)
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        code = _stored_code("retryable-code", "user-a", "org-a")
        code_key = f"{CODE_PREFIX}{code.code}"
        code_data = cache.get(code_key)
        message = f"owner {failure} unavailable"
        calls = _CacheCalls(
            owner_key=owner_key,
            fail_claim=message if failure == "claim" else None,
            meta_key=meta_key,
            fail_meta=message if failure == "metadata" else None,
        )
        monkeypatch.setattr(oauth_provider, "cache", calls.provider_cache())

        with pytest.raises(RuntimeError, match=message):
            await provider.exchange_authorization_code(CLIENT, code)

        assert cache.get(code_key) == code_data
        assert calls.token_writes == []
        assert calls.code_deletes == []
        assert cache.get(meta_key).get("owner_user_id") is None
        if failure == "claim":
            assert calls.claim_attempts == 1
            assert calls.claim_results == []
            assert cache.get(owner_key) is None
        else:
            calls.assert_claims(1, owner_set=cache.get(owner_key) is not None)
            assert cache.get(owner_key) == {
                "owner_user_id": "user-a",
                "owner_organization_id": "org-a",
            }

        # The same still-cached code completes once storage recovers.
        retry = _CacheCalls(owner_key=owner_key, meta_key=meta_key)
        monkeypatch.setattr(oauth_provider, "cache", retry.provider_cache())
        issued = await provider.exchange_authorization_code(CLIENT, code)

        # A claim already stored by the failed attempt is reused, not re-added.
        retry.assert_claims(
            1 if failure == "claim" else 0,
            owner_set=cache.get(owner_key) is not None,
        )
        retry.assert_code_deletes([code], consumed=1)
        assert cache.get(owner_key) == {
            "owner_user_id": "user-a",
            "owner_organization_id": "org-a",
        }
        meta = cache.get(meta_key)
        assert meta["owner_user_id"] == "user-a"
        assert meta["owner_organization_id"] == "org-a"
        assert cache.get(f"{ACCESS_PREFIX}{issued.access_token}") is not None
        assert cache.get(f"{REFRESH_PREFIX}{issued.refresh_token}") is not None

    async def test_duplicate_code_losing_the_delete_keeps_the_same_owner(
        self, monkeypatch, provider
    ):
        client_id = CLIENT.client_id
        meta_key = _registered_client_meta(client_id)
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        code = _stored_code("duplicate-code", "user-a", "org-a")
        calls = _CacheCalls(
            owner_key=owner_key, claim_barrier=Barrier(2), meta_key=meta_key
        )
        monkeypatch.setattr(oauth_provider, "cache", calls.provider_cache())

        async def exchange_duplicate():
            async with ThreadSensitiveContext():
                return await provider.exchange_authorization_code(CLIENT, code)

        outcomes = await asyncio.gather(
            exchange_duplicate(), exchange_duplicate(), return_exceptions=True
        )
        refused = [outcome for outcome in outcomes if isinstance(outcome, TokenError)]
        issued = [
            outcome for outcome in outcomes if not isinstance(outcome, BaseException)
        ]

        calls.assert_claims(2, owner_set=cache.get(owner_key) is not None)
        calls.assert_owner_writes(cache.get(owner_key), meta_writes=2)
        # Both submissions tried to consume the code; one DEL removed it.
        calls.assert_code_deletes([code, code], consumed=1)
        assert len(refused) == 1
        assert refused[0].error == "invalid_grant"
        assert len(issued) == 1
        assert cache.get(owner_key) == {
            "owner_user_id": "user-a",
            "owner_organization_id": "org-a",
        }
        meta = cache.get(meta_key)
        assert meta["owner_user_id"] == "user-a"
        assert meta["owner_organization_id"] == "org-a"


def _registered_client_meta(client_id):
    meta_key = f"{CLIENT_META_PREFIX}{client_id}"
    cache.set(
        meta_key,
        {"registered_at": int(time.time()), "source": "source-hash"},
        CLIENT_TTL,
    )
    return meta_key


def _stored_code(code_value, user_id, organization_id=None):
    code = FutureAGIAuthorizationCode(
        code=code_value,
        scopes=["evaluations"],
        expires_at=time.time() + 600,
        client_id=CLIENT.client_id,
        code_challenge="challenge-value",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=user_id,
        organization_id=organization_id or f"org-{user_id}",
    )
    cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), 600)
    return code


class _CacheCalls:
    """Records, and optionally fails or synchronizes, the provider's owner
    claim, owner-metadata write, code DEL and token writes.

    It replaces ``mcp_server.oauth_provider.cache``, not a backend class or
    instance: other tests can leave an instance attribute on the shared cache
    (a monkeypatch undo on ``django.core.cache.cache`` does), which would hide
    a class-level patch. Each operation is looked up on ``caches["default"]``
    when it is called, in the calling thread, as ``django.core.cache.cache``
    does, so the real per-thread backend runs underneath.
    """

    def __init__(
        self,
        *,
        owner_key,
        claim_barrier=None,
        fail_claim=None,
        meta_key=None,
        fail_meta=None,
    ):
        self.owner_key = owner_key
        self.claim_barrier = claim_barrier
        self.fail_claim = fail_claim
        self.meta_key = meta_key
        self.fail_meta = fail_meta
        self.lock = Lock()
        self.claim_attempts = 0
        self.claim_results = []
        self.code_deletes = []
        self.token_writes = []
        self.owner_writes = []
        self.meta_writes = []

    def provider_cache(self):
        return _ProviderCache(self)

    def add(self, key, value, *args, **kwargs):
        real_add = caches["default"].add
        if key != self.owner_key:
            return real_add(key, value, *args, **kwargs)
        with self.lock:
            self.claim_attempts += 1
        if self.fail_claim:
            raise RuntimeError(self.fail_claim)
        if self.claim_barrier is not None:
            # Both claimants arrive before either runs the real add; a bounded
            # wait fails a lone claimant instead of hanging.
            self.claim_barrier.wait(timeout=5)
        added = real_add(key, value, *args, **kwargs)
        with self.lock:
            self.claim_results.append(added)
        return added

    def set(self, key, value, *args, **kwargs):
        if key.startswith((ACCESS_PREFIX, REFRESH_PREFIX)):
            with self.lock:
                self.token_writes.append(key)
        if key == self.owner_key:
            with self.lock:
                self.owner_writes.append(("set", value))
        if self.fail_meta and key == self.meta_key:
            raise RuntimeError(self.fail_meta)
        if key == self.meta_key:
            with self.lock:
                self.meta_writes.append(dict(value))
        return caches["default"].set(key, value, *args, **kwargs)

    def delete(self, key, *args, **kwargs):
        if key == self.owner_key:
            with self.lock:
                self.owner_writes.append(("delete", None))
        deleted = caches["default"].delete(key, *args, **kwargs)
        if key.startswith(CODE_PREFIX):
            with self.lock:
                self.code_deletes.append((key, deleted))
        return deleted

    def assert_claims(self, expected, *, owner_set):
        assert self.claim_attempts == expected, (
            f"{self.claim_attempts} owner claims reached the intercepted add, "
            f"expected {expected}: the claim bypassed cache.add"
        )
        assert len(self.claim_results) == expected
        # One intercepted add stored the owner key; with no add this call, an
        # earlier attempt's claim is the one that stands.
        assert self.claim_results.count(True) == (1 if expected else 0)
        assert owner_set, "no owner claim is stored"

    def assert_owner_writes(self, owner, *, meta_writes):
        # The owner key is written only by the atomic add; a later set or
        # delete would let the last writer replace the claimed owner.
        assert self.owner_writes == [], (
            f"owner key changed outside cache.add: {self.owner_writes}"
        )
        # Every exchange mirrors the claimed winner into the client record,
        # never its own proposal, whichever write lands last.
        assert len(self.meta_writes) == meta_writes
        for written in self.meta_writes:
            assert written["owner_user_id"] == owner["owner_user_id"]
            assert written["owner_organization_id"] == owner["owner_organization_id"]

    def assert_code_deletes(self, codes, *, consumed):
        keys = sorted(f"{CODE_PREFIX}{code.code}" for code in codes)
        assert sorted(key for key, _ in self.code_deletes) == keys, (
            f"code DELs {self.code_deletes} do not match the exchanges"
        )
        assert [deleted for _, deleted in self.code_deletes].count(True) == consumed
        for key in set(keys):
            assert cache.get(key) is None


class _ProviderCache:
    """Stands in for ``mcp_server.oauth_provider.cache``. add, set and delete
    go through the recorder; anything else resolves on ``caches["default"]``
    at access time, in the calling thread."""

    def __init__(self, calls):
        self._calls = calls

    def add(self, *args, **kwargs):
        return self._calls.add(*args, **kwargs)

    def set(self, *args, **kwargs):
        return self._calls.set(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return self._calls.delete(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(caches["default"], name)


REGISTRATION = {
    "redirect_uris": ["https://client.example.com/callback"],
    "token_endpoint_auth_method": "client_secret_post",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "client_name": "Synthetic MCP client",
}


def _app(monkeypatch):
    from mcp_server import mcp_app

    monkeypatch.setattr(mcp_app, "_oauth_app", None)
    return mcp_app.get_mcp_oauth_app()


async def _register(http, source):
    return await http.post(
        "/register", json=REGISTRATION, headers={"X-Forwarded-For": source}
    )


class TestRegistrationLimit:
    async def test_per_source_limit(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 2)
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            statuses = [
                (await _register(http, "203.0.113.7")).status_code for _ in range(3)
            ]
            other = await _register(http, "198.51.100.4")

        assert statuses == [201, 201, 429]
        assert other.status_code == 201

    def test_each_tripped_limit_is_logged(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
        monkeypatch.setattr(oauth_registration_limit, "TOTAL_LIMIT", 2)
        with capture_logs() as logs:
            assert oauth_registration_limit.admit("source-a")
            assert not oauth_registration_limit.admit("source-a")
            assert oauth_registration_limit.admit("source-b")
            assert not oauth_registration_limit.admit("source-c")

        limited = [e for e in logs if e["event"] == "mcp_oauth_registration_limited"]
        assert [(e["limit"], e["log_level"]) for e in limited] == [
            ("source", "warning"),
            ("total", "error"),
        ]

    async def test_total_limit(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "TOTAL_LIMIT", 2)
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            statuses = [
                (await _register(http, f"203.0.113.{n}")).status_code
                for n in range(1, 4)
            ]

        assert statuses == [201, 201, 429]

    async def test_refusal_is_an_oauth_error_with_retry_after(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 0)
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            response = await _register(http, "203.0.113.9")

        assert response.status_code == 429
        assert response.json()["error"] == "too_many_requests"
        assert int(response.headers["retry-after"]) > 0

    async def test_registered_client_records_its_source(self, monkeypatch):
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            first = (await _register(http, "203.0.113.7")).json()
            second = (await _register(http, "198.51.100.4")).json()

        first_meta = cache.get(f"{CLIENT_META_PREFIX}{first['client_id']}")
        second_meta = cache.get(f"{CLIENT_META_PREFIX}{second['client_id']}")
        assert first_meta["source"] and second_meta["source"]
        assert first_meta["source"] != second_meta["source"]
        assert "203.0.113.7" not in str(first_meta)

    async def test_other_routes_are_not_counted(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 0)
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            response = await http.get("/.well-known/oauth-authorization-server")

        assert response.status_code == 200


def _revoke_connection(user):
    from mcp_server.models.connection import MCPConnection

    MCPConnection.no_workspace_objects.filter(user=user).update(is_active=False)


class _LegacyTokenEndpoint:
    """Helpers for the /mcp/oauth/token/ grants."""

    def _issue(self, user, workspace):
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        )
        self._add_client("legacy-refresh-client")
        self._code(user, workspace, "legacy-refresh-code")
        # The exchange uses the user's enabled connection and never makes one.
        grant_connection(user.id, user.organization_id, workspace.id)
        issued = self._exchange("legacy-refresh-code")
        assert issued.status_code == 200
        return issued.data["refresh_token"]

    def _add_client(self, client_id):
        from mcp_server.models.oauth_client import MCPOAuthClient
        from mcp_server.oauth_utils import hash_client_secret

        return MCPOAuthClient.objects.create(
            client_id=client_id,
            client_secret_hash=hash_client_secret("test-secret"),
            name="Test Client",
            redirect_uris=["https://example.com/callback"],
        )

    def _code(self, user, workspace, code, client_id="legacy-refresh-client"):
        from mcp_server.models.oauth_client import MCPOAuthClient
        from mcp_server.models.oauth_code import MCPOAuthCode

        return MCPOAuthCode.objects.create(
            code=code,
            client=MCPOAuthClient.objects.get(client_id=client_id),
            user=user,
            organization=user.organization,
            workspace=workspace,
            redirect_uri="https://example.com/callback",
            scope=["evaluations"],
        )

    def _exchange(self, code, client_id="legacy-refresh-client"):
        from rest_framework.test import APIClient

        return APIClient().post(
            "/mcp/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "client_secret": "test-secret",
                "redirect_uri": "https://example.com/callback",
            },
            format="json",
        )

    def _refresh(self, refresh_token):
        from rest_framework.test import APIClient

        return APIClient().post(
            "/mcp/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": "legacy-refresh-client",
                "client_secret": "test-secret",
            },
            format="json",
        )


@pytest.mark.django_db
class TestLegacyRefreshFollowsTheAccount(_LegacyTokenEndpoint):
    """The /mcp/oauth/token/ refresh grant checks the account like the
    provider's refresh does."""

    def test_active_member_can_refresh(self, user, workspace):
        refresh_token = self._issue(user, workspace)

        response = self._refresh(refresh_token)

        assert response.status_code == 200
        assert response.data["access_token"]

    @pytest.mark.parametrize(
        "change", [_deactivate_user, _revoke_membership, _revoke_connection]
    )
    def test_inactive_account_or_revoked_connection_cannot_refresh(
        self, user, workspace, change
    ):
        refresh_token = self._issue(user, workspace)
        change(user)

        response = self._refresh(refresh_token)

        assert response.status_code == 400
        # The same body as any other refused refresh token, whatever the reason.
        assert response.data == {"error": "invalid_grant"}

    def test_unknown_refresh_token_body_matches_the_other_refusals(
        self, user, workspace
    ):
        self._issue(user, workspace)

        response = self._refresh("not-a-refresh-token")

        assert response.status_code == 400
        assert response.data == {"error": "invalid_grant"}

    def test_turned_off_connection_cannot_refresh(self, user, workspace):
        refresh_token = self._issue(user, workspace)
        _turn_off_connection(user, workspace)

        response = self._refresh(refresh_token)

        assert response.status_code == 400
        assert response.data == {"error": "invalid_grant"}

    @pytest.mark.parametrize(
        "remove",
        [_soft_delete_after_turning_off, _bulk_delete],
        ids=["soft-delete", "bulk-delete"],
    )
    def test_old_refresh_token_stays_refused_after_a_new_consent(
        self, user, workspace, remove
    ):
        old = self._issue(user, workspace)
        old_connection = _connection(user, workspace)
        remove(old_connection)
        # The user turns MCP on again in settings, which makes a new
        # connection; the exchange itself never makes one.
        grant_connection(user.id, user.organization_id, workspace.id)
        self._code(user, workspace, "consent-after-delete")

        new = self._exchange("consent-after-delete")

        # The old refresh token belonged to the connection that was removed
        # and stays refused.
        assert new.status_code == 200
        assert _connection(user, workspace).pk != old_connection.pk
        refused = self._refresh(old)
        assert refused.status_code == 400
        assert refused.data == {"error": "invalid_grant"}
        assert self._refresh(new.data["refresh_token"]).status_code == 200

    def test_legacy_refresh_after_workspace_removal_is_refused(self, user, workspace):
        member, own_workspace, ws_membership = workspace_member(user.organization)
        refresh_token = self._issue(member, own_workspace)
        remove_from_workspace(ws_membership)

        response = self._refresh(refresh_token)

        assert response.status_code == 400
        assert response.data == {"error": "invalid_grant"}

    def test_turn_off_during_the_refresh_stays_and_nothing_is_issued(
        self, monkeypatch, user, workspace
    ):
        from mcp_server.views import oauth as oauth_views

        refresh_token = self._issue(user, workspace)
        before = _connection(user, workspace).oauth_token_encrypted
        mint_access = oauth_views.generate_oauth_token

        def turn_off_then_mint(**kwargs):
            # The user turns the connection off after the refresh read it as
            # enabled and before the refresh stores the new token.
            _turn_off_connection(user, workspace)
            return mint_access(**kwargs)

        monkeypatch.setattr(oauth_views, "generate_oauth_token", turn_off_then_mint)

        response = self._refresh(refresh_token)

        assert response.status_code == 400
        assert response.data == {"error": "invalid_grant"}
        connection = _connection(user, workspace)
        assert connection.is_active is False
        assert connection.oauth_token_encrypted == before

    def test_new_consent_during_the_refresh_wins(self, monkeypatch, user, workspace):
        from mcp_server.models.connection import MCPConnection
        from mcp_server.views import oauth as oauth_views

        refresh_token = self._issue(user, workspace)
        mint_access = oauth_views.generate_oauth_token

        def new_consent_then_mint(**kwargs):
            # A new consent stores a new pair after the refresh read the
            # connection and before the refresh stores its token.
            MCPConnection.no_workspace_objects.filter(
                user=user, workspace=workspace, deleted=False
            ).update(
                oauth_token_encrypted="synthetic-newer-access",
                oauth_refresh_token_encrypted="synthetic-newer-refresh",
            )
            return mint_access(**kwargs)

        monkeypatch.setattr(oauth_views, "generate_oauth_token", new_consent_then_mint)

        response = self._refresh(refresh_token)

        assert response.status_code == 400
        assert response.data == {"error": "invalid_grant"}
        connection = _connection(user, workspace)
        assert connection.oauth_token_encrypted == "synthetic-newer-access"


@pytest.mark.django_db
class TestLegacyCodeFollowsTheAccount(_LegacyTokenEndpoint):
    """An outstanding /mcp/oauth/token/ code issues nothing once its user is
    deactivated or removed from the organization or the code's workspace."""

    def _outstanding_code(self, user, workspace, code):
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        )
        self._add_client("legacy-refresh-client")
        self._code(user, workspace, code)

    def _assert_spent_and_nothing_issued(self, response, user, code):
        from mcp_server.models.connection import MCPConnection
        from mcp_server.models.oauth_code import MCPOAuthCode

        assert response.status_code == 400
        assert response.data == {"error": "invalid_grant"}
        assert MCPOAuthCode.objects.get(code=code).used is True
        assert not MCPConnection.no_workspace_objects.filter(user=user).exists()

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_legacy_code_of_a_deactivated_user_or_removed_member_issues_nothing(
        self, user, workspace, change
    ):
        self._outstanding_code(user, workspace, "legacy-inactive-code")
        change(user)

        response = self._exchange("legacy-inactive-code")

        self._assert_spent_and_nothing_issued(response, user, "legacy-inactive-code")

    def test_legacy_code_after_workspace_removal_issues_nothing(self, user, workspace):
        member, own_workspace, ws_membership = workspace_member(user.organization)
        self._outstanding_code(member, own_workspace, "legacy-removed-code")
        remove_from_workspace(ws_membership)

        response = self._exchange("legacy-removed-code")

        self._assert_spent_and_nothing_issued(response, member, "legacy-removed-code")

    @pytest.mark.parametrize("state", ["missing", "soft-deleted", "bulk-deleted"])
    def test_legacy_code_without_its_connection_issues_nothing(
        self, user, workspace, state
    ):
        self._outstanding_code(user, workspace, "legacy-no-connection")
        if state != "missing":
            connection = grant_connection(user.id, user.organization_id, workspace.id)
            if state == "soft-deleted":
                _soft_delete_after_turning_off(connection)
            else:
                _bulk_delete(connection)

        response = self._exchange("legacy-no-connection")

        # The code is spent, and no connection is made in its place.
        self._assert_spent_and_nothing_issued(response, user, "legacy-no-connection")


def _pin_updated_at(connection, at):
    from mcp_server.models.connection import MCPConnection

    MCPConnection.no_workspace_objects.filter(pk=connection.pk).update(updated_at=at)


def _set_code_issued_at(code, at):
    from mcp_server.models.oauth_code import MCPOAuthCode

    MCPOAuthCode.objects.filter(pk=code.pk).update(created_at=at)


@pytest.mark.django_db
class TestLegacyCodeExchangeOnATurnedOffConnection(_LegacyTokenEndpoint):
    """Consent never turns a connection back on. A code exchange on a
    turned-off connection is refused, whenever its code was issued, and
    issues nothing; the user turns the connection on again in settings."""

    @pytest.mark.parametrize(
        "code_offset", [-2, 2], ids=["issued-before-off", "issued-after-off"]
    )
    def test_code_is_refused_whatever_its_issue_time(
        self, user, workspace, code_offset
    ):
        from django.utils import timezone

        self._issue(user, workspace)
        before = _connection(user, workspace).oauth_refresh_token_encrypted
        code = self._code(user, workspace, "consent-while-off")
        connection = _turn_off_connection(user, workspace)
        # Pin the times so the code reads as issued before or after the
        # turn-off. Neither lets it through.
        now = timezone.now()
        _pin_updated_at(connection, now)
        _set_code_issued_at(code, now + timedelta(minutes=code_offset))

        refused = self._exchange("consent-while-off")

        assert refused.status_code == 400
        assert refused.data == {"error": "invalid_grant"}
        connection = _connection(user, workspace)
        assert connection.is_active is False
        assert connection.oauth_refresh_token_encrypted == before

    def test_another_clients_consent_does_not_let_an_older_code_through(
        self, user, workspace
    ):
        self._issue(user, workspace)
        self._add_client("legacy-client-b")
        self._code(user, workspace, "client-b-code", client_id="legacy-client-b")
        _turn_off_connection(user, workspace)
        self._code(user, workspace, "client-a-consent")

        client_a = self._exchange("client-a-consent")
        client_b = self._exchange("client-b-code", client_id="legacy-client-b")

        for refused in (client_a, client_b):
            assert refused.status_code == 400
            assert refused.data == {"error": "invalid_grant"}
        assert _connection(user, workspace).is_active is False

    def test_turn_off_during_the_exchange_stays_and_nothing_is_issued(
        self, monkeypatch, user, workspace
    ):
        from mcp_server.views import oauth as oauth_views

        self._issue(user, workspace)
        before = _connection(user, workspace).oauth_refresh_token_encrypted
        self._code(user, workspace, "in-flight")
        mint_refresh = oauth_views.generate_refresh_token

        def turn_off_then_mint(**kwargs):
            # The user turns the connection off after the exchange read it
            # as enabled and before the exchange stores the new tokens.
            _turn_off_connection(user, workspace)
            return mint_refresh(**kwargs)

        monkeypatch.setattr(oauth_views, "generate_refresh_token", turn_off_then_mint)

        refused = self._exchange("in-flight")

        assert refused.status_code == 400
        assert refused.data == {"error": "invalid_grant"}
        connection = _connection(user, workspace)
        assert connection.is_active is False
        assert connection.oauth_refresh_token_encrypted == before

    def test_consent_after_turning_on_in_settings_works(self, user, workspace):
        self._issue(user, workspace)
        connection = _turn_off_connection(user, workspace)
        connection.is_active = True
        connection.save()
        self._code(user, workspace, "consent-after-on")

        issued = self._exchange("consent-after-on")

        assert issued.status_code == 200
        assert _connection(user, workspace).is_active is True
        assert self._refresh(issued.data["refresh_token"]).status_code == 200


class TestRefreshDuringAnOutage:
    async def test_the_token_endpoint_answers_5xx_and_keeps_the_token(
        self, monkeypatch
    ):
        def check(user_id, organization_id):
            raise OperationalError("server closed the connection unexpectedly")

        monkeypatch.setattr(oauth_provider, "_principal_is_active", check)
        transport = httpx.ASGITransport(
            app=_app(monkeypatch), raise_app_exceptions=False
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            client = (await _register(http, "203.0.113.20")).json()
            refresh = FutureAGIRefreshToken(
                token="refresh-outage",
                client_id=client["client_id"],
                scopes=["evaluations"],
                user_id="00000000-0000-4000-8000-000000000001",
                organization_id="00000000-0000-4000-8000-000000000002",
            )
            cache.set(
                f"{REFRESH_PREFIX}{refresh.token}", refresh.model_dump(mode="json"), 600
            )
            response = await http.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh.token,
                    "client_id": client["client_id"],
                    "client_secret": client["client_secret"],
                },
            )

        assert response.status_code >= 500
        assert cache.get(f"{REFRESH_PREFIX}{refresh.token}") is not None

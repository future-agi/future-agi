"""Regression tests for OAuth bearer tenant-claim validation (issue #1139).

A bearer token authenticates as the organization and workspace named in the
token, not as whatever organization the user currently belongs to. A revoked
token, or one whose paired refresh token was revoked, is refused, and so is a
token no longer on record, a token of a user removed from its workspace, and
a token whose MCP connection is turned off.
"""

import time

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache, caches
from mcp.shared.auth import OAuthClientInformationFull

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from mcp_server import oauth_provider
from mcp_server.oauth_provider import (
    ACCESS_TTL,
    CODE_PREFIX,
    CODE_TTL,
    REFRESH_PREFIX,
    REVOKED_ACCESS_PREFIX,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
    _revoked_access_key,
)
from mcp_server.oauth_utils import generate_oauth_token
from mcp_server.tests._oauth_fixtures import (
    LIVE_ACCESS_PREFIX,
    consented_connection_id,
    live_oauth_token,
    remove_from_workspace,
    workspace_member,
)


def _token(user, organization, workspace=None, expires_in=3600):
    # Recorded as live, as the provider records every token it issues.
    token, _ = live_oauth_token(
        user_id=user.id,
        org_id=organization.id,
        workspace_id=workspace.id if workspace else None,
        client_id="test-client",
        scope=["evaluations"],
        expires_in=expires_in,
    )
    return token


def _authenticate(token):
    from mcp_server.mcp_app import _authenticate_via_oauth

    return _authenticate_via_oauth(token)


@pytest.mark.django_db
class TestOAuthBearerTenantClaims:
    def test_token_for_current_org_and_workspace_authenticates(self, user, workspace):
        ctx = _authenticate(_token(user, user.organization, workspace))

        assert ctx is not None
        assert ctx.user.id == user.id
        assert ctx.organization.id == user.organization_id
        assert ctx.workspace.id == workspace.id

    def test_token_without_workspace_claim_uses_default(self, user, workspace):
        ctx = _authenticate(_token(user, user.organization))

        assert ctx is not None
        assert ctx.organization.id == user.organization_id
        assert ctx.workspace.id == workspace.id

    def test_token_stays_in_its_org_after_user_moves(self, user, workspace):
        """The token must not follow ``user.organization`` to a new tenant."""
        token = _token(user, user.organization, workspace)

        other = Organization.objects.create(name="Other Organization")
        user.organization = other
        user.save(update_fields=["organization"])

        ctx = _authenticate(token)

        assert ctx is not None
        assert ctx.organization.id != other.id
        assert ctx.workspace.id == workspace.id

    def test_token_is_rejected_after_membership_is_revoked(self, user, workspace):
        token = _token(user, user.organization, workspace)

        membership = OrganizationMembership.no_workspace_objects.get(
            user=user, organization=user.organization
        )
        membership.is_active = False
        membership.save(update_fields=["is_active"])

        assert _authenticate(token) is None

    def test_token_for_org_without_membership_is_rejected(self, user, workspace):
        other = Organization.objects.create(name="Other Organization")

        assert _authenticate(_token(user, other)) is None

    def test_token_for_invited_org_authenticates(self, user, workspace):
        from accounts.models.workspace import WorkspaceMembership

        other = Organization.objects.create(name="Invited Organization")
        invited = OrganizationMembership.no_workspace_objects.create(
            user=user, organization=other, is_active=True
        )
        other_workspace = Workspace.objects.create(
            name="Invited Workspace",
            organization=other,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        # A member-level invite reaches the workspace it was invited to.
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=other_workspace,
            is_active=True,
            organization_membership=invited,
        )

        ctx = _authenticate(_token(user, other, other_workspace))

        assert ctx is not None
        assert ctx.organization.id == other.id
        assert ctx.workspace.id == other_workspace.id

    def test_inactive_workspace_claim_is_rejected(self, user, workspace):
        token = _token(user, user.organization, workspace)

        workspace.is_active = False
        workspace.save(update_fields=["is_active"])

        assert _authenticate(token) is None

    def test_deleted_workspace_claim_is_rejected(self, user, workspace):
        token = _token(user, user.organization, workspace)

        workspace.delete()

        assert _authenticate(token) is None

    def test_workspace_from_another_org_is_rejected(self, user, workspace):
        other = Organization.objects.create(name="Other Organization")
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=other,
            is_default=True,
            is_active=True,
            created_by=user,
        )

        assert _authenticate(_token(user, user.organization, other_workspace)) is None


CLIENT = OAuthClientInformationFull(
    client_id="test-client", redirect_uris=["https://client.example.com/callback"]
)


def _revoke_access_token(provider, token):
    # /revoke loads the presented token, then revokes whatever loaded.
    loaded = async_to_sync(provider.load_access_token)(token)
    assert loaded is not None
    async_to_sync(provider.revoke_token)(loaded)


def _issue_pair(provider, user, workspace, code_value):
    """Exchange an approved code for an access and refresh token, the same
    provider call the /token route makes."""
    code = FutureAGIAuthorizationCode(
        code=code_value,
        scopes=["evaluations"],
        expires_at=time.time() + CODE_TTL,
        client_id=CLIENT.client_id,
        code_challenge="challenge-value",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=str(user.id),
        organization_id=str(user.organization_id),
        workspace_id=str(workspace.id),
        connection_id=consented_connection_id(
            user.id, user.organization_id, workspace.id
        ),
    )
    cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), CODE_TTL)
    return async_to_sync(provider.exchange_authorization_code)(CLIENT, code)


def _rotate(provider, refresh_token):
    """Exchange a refresh token, the same provider call the /token route makes."""
    refresh = async_to_sync(provider.load_refresh_token)(CLIENT, refresh_token)
    assert refresh is not None
    return async_to_sync(provider.exchange_refresh_token)(
        CLIENT, refresh, ["evaluations"]
    )


class _FailingCache:
    """Stands in for the provider's cache when the cache cannot be reached."""

    def get(self, *args, **kwargs):
        raise ConnectionError("cache unavailable")


class _RecordingCache:
    """Stands in for the provider's cache, recording the timeout of each set
    and passing every call through to the real cache."""

    def __init__(self):
        self.timeouts = {}

    def set(self, key, value, timeout=None, *args, **kwargs):
        self.timeouts[key] = timeout
        return caches["default"].set(key, value, timeout, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(caches["default"], name)


class _FailOnceSetCache:
    """Stands in for the provider's cache, failing the first set of one key
    and passing every other call through to the real cache."""

    def __init__(self, key):
        self.key = key
        self.failed = False

    def set(self, key, value, timeout=None, *args, **kwargs):
        if key == self.key and not self.failed:
            self.failed = True
            raise ConnectionError("cache unavailable")
        return caches["default"].set(key, value, timeout, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(caches["default"], name)


@pytest.mark.django_db
class TestRevokedBearerTokens:
    @pytest.fixture(autouse=True)
    def _clear_cache(self):
        cache.clear()
        yield
        cache.clear()

    @pytest.fixture(autouse=True)
    def _keep_test_connection(self, monkeypatch):
        # The code exchange recycles stale database connections; inside a
        # test transaction that would close the test's own connection.
        monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)

    @pytest.fixture
    def provider(self):
        return FutureAGIOAuthProvider(frontend_url="https://app.example.com")

    def test_revoked_token_is_refused_while_another_still_authenticates(
        self, provider, user, workspace
    ):
        revoked = _token(user, user.organization, workspace)
        kept = _token(user, user.organization, workspace)
        assert revoked != kept
        assert _authenticate(revoked) is not None
        assert _authenticate(kept) is not None

        _revoke_access_token(provider, revoked)

        assert _authenticate(revoked) is None
        ctx = _authenticate(kept)
        assert ctx is not None
        assert ctx.user.id == user.id

    def test_respelled_copy_of_a_revoked_token_is_refused(
        self, provider, user, workspace
    ):
        revoked = _token(user, user.organization, workspace)
        kept = _token(user, user.organization, workspace)

        _revoke_access_token(provider, revoked)

        # Base64 decoding skips the stray character, so the respelled copy of
        # the other token still decrypts and authenticates.
        assert _authenticate(f"{kept}!") is not None
        assert _authenticate(f"{revoked}!") is None

    def test_cache_error_while_checking_revocation_propagates(
        self, monkeypatch, user, workspace
    ):
        token = _token(user, user.organization, workspace)
        assert _authenticate(token) is not None

        monkeypatch.setattr(oauth_provider, "cache", _FailingCache())

        with pytest.raises(ConnectionError, match="cache unavailable"):
            _authenticate(token)

    def test_revocation_lasts_for_the_rest_of_the_tokens_life(
        self, monkeypatch, provider, user, workspace
    ):
        # Longer than the default access lifetime, so a fixed marker lifetime
        # would end before the token does.
        token, expires = generate_oauth_token(
            user_id=user.id,
            org_id=user.organization_id,
            workspace_id=workspace.id,
            client_id="test-client",
            scope=["evaluations"],
            expires_in=2 * ACCESS_TTL,
        )
        recording = _RecordingCache()
        monkeypatch.setattr(oauth_provider, "cache", recording)

        _revoke_access_token(provider, token)

        timeout = recording.timeouts[_revoked_access_key(token)]
        assert timeout >= expires.timestamp() - time.time()
        assert timeout <= 2 * ACCESS_TTL + 2
        assert _authenticate(token) is None

    def test_access_token_is_refused_after_its_refresh_token_is_revoked(
        self, provider, user, workspace
    ):
        revoked = _issue_pair(provider, user, workspace, "code-revoked")
        kept = _issue_pair(provider, user, workspace, "code-kept")
        assert _authenticate(revoked.access_token) is not None

        refresh = async_to_sync(provider.load_refresh_token)(
            CLIENT, revoked.refresh_token
        )
        assert refresh is not None
        async_to_sync(provider.revoke_token)(refresh)

        assert _authenticate(revoked.access_token) is None
        assert async_to_sync(provider.load_access_token)(revoked.access_token) is None
        assert _authenticate(kept.access_token) is not None

    def test_refresh_token_stops_loading_after_its_access_token_is_revoked(
        self, provider, user, workspace
    ):
        revoked = _issue_pair(provider, user, workspace, "code-revoked")
        kept = _issue_pair(provider, user, workspace, "code-kept")

        _revoke_access_token(provider, revoked.access_token)

        load_refresh = async_to_sync(provider.load_refresh_token)
        assert load_refresh(CLIENT, revoked.refresh_token) is None
        assert load_refresh(CLIENT, kept.refresh_token) is not None
        assert _authenticate(kept.access_token) is not None

    def test_retry_after_failed_access_revocation_revokes_both_tokens(
        self, monkeypatch, provider, user, workspace
    ):
        pair = _issue_pair(provider, user, workspace, "code-retry")
        failing = _FailOnceSetCache(_revoked_access_key(pair.access_token))
        monkeypatch.setattr(oauth_provider, "cache", failing)

        with pytest.raises(ConnectionError, match="cache unavailable"):
            _revoke_access_token(provider, pair.access_token)
        assert failing.failed

        # The access token still loads, so a second /revoke call can finish.
        _revoke_access_token(provider, pair.access_token)

        load_refresh = async_to_sync(provider.load_refresh_token)
        assert load_refresh(CLIENT, pair.refresh_token) is None
        assert _authenticate(pair.access_token) is None

    def test_refresh_record_stored_before_pairing_still_revokes(
        self, monkeypatch, provider, user, workspace
    ):
        # A record written before pairs were recorded has neither pairing field.
        refresh_value = "refresh-without-pairing"
        record = FutureAGIRefreshToken(
            token=refresh_value,
            client_id=CLIENT.client_id,
            scopes=["evaluations"],
            user_id=str(user.id),
            organization_id=str(user.organization_id),
            workspace_id=str(workspace.id),
        ).model_dump(mode="json")
        record.pop("access_token_hash")
        record.pop("access_expires_at")
        cache.set(f"{REFRESH_PREFIX}{refresh_value}", record, ACCESS_TTL)
        other_access = _token(user, user.organization, workspace)

        load_refresh = async_to_sync(provider.load_refresh_token)
        refresh = load_refresh(CLIENT, refresh_value)
        assert refresh is not None
        assert refresh.access_token_hash is None
        assert refresh.access_expires_at is None

        recording = _RecordingCache()
        monkeypatch.setattr(oauth_provider, "cache", recording)
        async_to_sync(provider.revoke_token)(refresh)

        assert cache.get(f"{REFRESH_PREFIX}{refresh_value}") is None
        assert load_refresh(CLIENT, refresh_value) is None
        # No access token is named, so no access marker is written.
        assert not [
            key for key in recording.timeouts if key.startswith(REVOKED_ACCESS_PREFIX)
        ]
        assert _authenticate(other_access) is not None

    def test_live_record_prefix_matches_the_provider(self):
        assert LIVE_ACCESS_PREFIX == oauth_provider.ACCESS_LIVE_PREFIX

    def test_bearer_that_was_never_recorded_is_refused(self, user, workspace):
        assert _authenticate(_bare_token(user, workspace)) is None

    def test_revoked_access_token_stays_refused_after_its_marker_is_lost(
        self, provider, user, workspace
    ):
        pair = _issue_pair(provider, user, workspace, "code-marker-lost")
        _revoke_access_token(provider, pair.access_token)

        cache.delete(_revoked_access_key(pair.access_token))

        assert _authenticate(pair.access_token) is None

    def test_revoked_via_refresh_token_stays_refused_after_the_marker_is_lost(
        self, provider, user, workspace
    ):
        pair = _issue_pair(provider, user, workspace, "code-refresh-marker-lost")
        refresh = async_to_sync(provider.load_refresh_token)(CLIENT, pair.refresh_token)
        async_to_sync(provider.revoke_token)(refresh)

        cache.delete(_revoked_access_key(pair.access_token))

        assert _authenticate(pair.access_token) is None

    def test_provider_bearer_is_refused_after_cache_loss(
        self, provider, user, workspace
    ):
        pair = _issue_pair(provider, user, workspace, "code-cache-loss")
        assert _authenticate(pair.access_token) is not None

        cache.clear()

        assert _authenticate(pair.access_token) is None

    def test_refreshed_access_token_is_live_on_mcp(self, provider, user, workspace):
        # The refresh mint records the new token as live, as the code mint does.
        pair = _issue_pair(provider, user, workspace, "code-refreshed")
        refresh = async_to_sync(provider.load_refresh_token)(CLIENT, pair.refresh_token)
        assert refresh is not None

        refreshed = async_to_sync(provider.exchange_refresh_token)(
            CLIENT, refresh, ["evaluations"]
        )

        assert refreshed.access_token != pair.access_token
        ctx = _authenticate(refreshed.access_token)
        assert ctx is not None
        assert ctx.user.id == user.id
        assert ctx.workspace.id == workspace.id

    def test_previous_bearer_stops_at_rotation(self, provider, user, workspace):
        pair = _issue_pair(provider, user, workspace, "code-rotation")
        assert _authenticate(pair.access_token) is not None

        rotated = _rotate(provider, pair.refresh_token)

        assert _authenticate(pair.access_token) is None
        assert async_to_sync(provider.load_access_token)(pair.access_token) is None
        assert _authenticate(rotated.access_token) is not None

    @pytest.mark.parametrize("revoke", ["access", "refresh"])
    def test_revoking_the_newest_pair_leaves_no_bearer_of_the_grant(
        self, provider, user, workspace, revoke
    ):
        pair = _issue_pair(provider, user, workspace, f"code-chain-{revoke}")
        rotated = _rotate(provider, pair.refresh_token)

        if revoke == "access":
            _revoke_access_token(provider, rotated.access_token)
        else:
            newest = async_to_sync(provider.load_refresh_token)(
                CLIENT, rotated.refresh_token
            )
            async_to_sync(provider.revoke_token)(newest)

        assert _authenticate(pair.access_token) is None
        assert _authenticate(rotated.access_token) is None

    @pytest.mark.parametrize("mint", ["code", "refresh"])
    def test_live_record_lasts_for_the_access_tokens_life(
        self, monkeypatch, provider, user, workspace, mint
    ):
        recording = _RecordingCache()
        monkeypatch.setattr(oauth_provider, "cache", recording)
        issued = _issue_pair(provider, user, workspace, f"code-live-ttl-{mint}")
        if mint == "refresh":
            refresh = async_to_sync(provider.load_refresh_token)(
                CLIENT, issued.refresh_token
            )
            issued = async_to_sync(provider.exchange_refresh_token)(
                CLIENT, refresh, ["evaluations"]
            )

        token_hash = oauth_provider._access_token_hash(issued.access_token)
        timeout = recording.timeouts[f"{LIVE_ACCESS_PREFIX}{token_hash}"]
        record = cache.get(f"{oauth_provider.ACCESS_PREFIX}{issued.access_token}")
        # Rounded up as the revocation marker is: it outlasts the token by at
        # most two seconds.
        assert timeout >= record["expires_at"] - time.time()
        assert timeout <= ACCESS_TTL + 2

    def test_legacy_bearer_authenticates_while_its_connection_holds_it(
        self, user, workspace
    ):
        token = _bare_token(user, workspace)
        _set_connection(user, workspace, active=True, access_token=token)

        assert _authenticate(token) is not None

    def test_legacy_bearer_replaced_by_a_refresh_is_refused(self, user, workspace):
        replaced = _bare_token(user, workspace)
        _set_connection(
            user, workspace, active=True, access_token=_bare_token(user, workspace)
        )

        assert _authenticate(replaced) is None

    def test_cache_error_while_checking_the_live_record_propagates(
        self, monkeypatch, user, workspace
    ):
        token = _token(user, user.organization, workspace)
        assert _authenticate(token) is not None

        monkeypatch.setattr(oauth_provider, "cache", _FailingLiveRecordCache())

        with pytest.raises(ConnectionError, match="cache unavailable"):
            _authenticate(token)


def _bare_token(user, workspace):
    """A token as the legacy views mint it: not recorded as live."""
    token, _ = generate_oauth_token(
        user_id=user.id,
        org_id=user.organization_id,
        workspace_id=workspace.id,
        client_id="test-client",
        scope=["evaluations"],
    )
    return token


def _set_connection(user, workspace, active, access_token=None):
    from mcp_server.models.connection import MCPConnection

    return MCPConnection.no_workspace_objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=active,
        oauth_token_encrypted=access_token,
    )


def _move_default_workspace(user, workspace):
    """Make a new workspace the organization's default in place of
    ``workspace``, as an admin changing the default does."""
    new_default = Workspace.objects.create(
        name="New default workspace",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_default=False)
    Workspace.no_workspace_objects.filter(pk=new_default.pk).update(is_default=True)
    return new_default


def _connection_of(user, workspace):
    from mcp_server.models.connection import MCPConnection

    return MCPConnection.no_workspace_objects.get(user=user, workspace=workspace)


class _FailingLiveRecordCache:
    """Stands in for the provider's cache, failing reads of live-token
    records and passing every other call through to the real cache."""

    def get(self, key, *args, **kwargs):
        if key.startswith(LIVE_ACCESS_PREFIX):
            raise ConnectionError("cache unavailable")
        return caches["default"].get(key, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(caches["default"], name)


@pytest.mark.django_db
class TestConnectionAndWorkspaceAccess:
    """A bearer stops working once its MCP connection is turned off or its
    user can no longer open the token's workspace."""

    def test_bearer_refused_after_its_connection_is_turned_off(self, user, workspace):
        token = _token(user, user.organization, workspace)
        connection = _connection_of(user, workspace)
        assert _authenticate(token) is not None

        connection.is_active = False
        connection.save()

        assert _authenticate(token) is None

    @pytest.mark.parametrize("delete", ["soft", "bulk"])
    def test_bearer_refused_once_its_connection_is_deleted(
        self, user, workspace, delete
    ):
        from mcp_server.models.connection import MCPConnection

        token = _token(user, user.organization, workspace)
        connection = _connection_of(user, workspace)
        assert _authenticate(token) is not None

        if delete == "soft":
            connection.delete()
        else:
            MCPConnection.no_workspace_objects.filter(pk=connection.pk).delete()

        assert _authenticate(token) is None
        # A new enabled connection for the same workspace, as the settings
        # page makes, does not bring the token back.
        _set_connection(user, workspace, active=True)
        assert _authenticate(token) is None

    def test_bearer_refused_once_the_default_workspace_moves(self, user, workspace):
        import dataclasses

        from mcp_server.mcp_app import _enabled_tools_for_context
        from mcp_server.models.connection import MCPConnection

        # No workspace claim: consent bound the grant to the default, A.
        token = _token(user, user.organization)
        ctx = _authenticate(token)
        assert ctx is not None and ctx.workspace.id == workspace.id
        new_default = _move_default_workspace(user, workspace)

        # The token now resolves to B while its connection is for A: refused,
        # never switched to B with A's tool settings.
        assert _authenticate(token) is None
        # A context bound to A but acting in B finds no tools, so tools/list
        # lists nothing and tools/call stops before any session or usage row.
        moved = dataclasses.replace(ctx, workspace=new_default)
        assert _enabled_tools_for_context(moved) == (None, set())
        assert not MCPConnection.no_workspace_objects.filter(
            user=user, workspace=new_default
        ).exists()

    def test_tools_for_a_bearer_never_create_a_connection(self, user, workspace):
        from mcp_server.mcp_app import _enabled_tools_for_context
        from mcp_server.models.connection import MCPConnection

        ctx = _authenticate(_token(user, user.organization, workspace))
        assert ctx is not None
        connection = _connection_of(user, workspace)
        assert ctx.connection_id == connection.id
        bound, _ = _enabled_tools_for_context(ctx)
        assert bound.pk == connection.pk

        # Deleted after the request authenticated: tools/list and tools/call
        # find no tools, and no connection is made in its place.
        connection.delete()

        assert _enabled_tools_for_context(ctx) == (None, set())
        assert not MCPConnection.no_workspace_objects.filter(user=user).exists()

    def test_turned_off_connection_in_another_workspace_does_not_block(
        self, user, workspace
    ):
        other = Workspace.objects.create(
            name="Other Workspace",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        _set_connection(user, other, active=False)

        assert _authenticate(_token(user, user.organization, workspace)) is not None

    def test_bearer_refused_after_removal_from_its_workspace(self, user, workspace):
        from mcp_server.mcp_app import WorkspaceDenied

        member, own_workspace, ws_membership = workspace_member(user.organization)
        token = _token(member, user.organization, own_workspace)
        assert _authenticate(token) is not None

        remove_from_workspace(ws_membership)

        with pytest.raises(WorkspaceDenied):
            _authenticate(token)

    def test_bearer_refused_after_removal_from_the_default_workspace(
        self, user, workspace
    ):
        from accounts.models.workspace import WorkspaceMembership
        from mcp_server.mcp_app import WorkspaceDenied
        from tfc.constants.levels import Level

        member, _, _ = workspace_member(user.organization)
        default_membership = WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=workspace,
            role="Workspace Admin",
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
            organization_membership=OrganizationMembership.no_workspace_objects.get(
                user=member, organization=user.organization
            ),
        )
        # No workspace claim: the token uses the organization's default.
        token = _token(member, user.organization)
        assert _authenticate(token).workspace.id == workspace.id

        remove_from_workspace(default_membership)

        with pytest.raises(WorkspaceDenied):
            _authenticate(token)

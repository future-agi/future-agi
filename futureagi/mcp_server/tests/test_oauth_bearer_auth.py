"""Regression tests for OAuth bearer tenant-claim validation (issue #1139).

A bearer token authenticates as the organization and workspace named in the
token, not as whatever organization the user currently belongs to. A revoked
token, or one whose paired refresh token was revoked, is refused.
"""

import time

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache, caches
from mcp.shared.auth import OAuthClientInformationFull

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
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
    _revoked_refresh_key,
)
from mcp_server.oauth_utils import generate_oauth_token


@pytest.fixture(autouse=True)
def _keep_test_connection(monkeypatch):
    from mcp_server import oauth_provider

    monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)


def _token(user, organization, workspace=None, expires_in=3600):
    token, _ = generate_oauth_token(
        user_id=user.id,
        org_id=organization.id,
        workspace_id=workspace.id if workspace else None,
        client_id="test-client",
        scope=["evaluations"],
        expires_in=expires_in,
        session_hash=user.get_session_auth_hash(),
    )
    return token


def _authenticate(token):
    from mcp_server.mcp_app import _authenticate_via_oauth

    return _authenticate_via_oauth(token)


@pytest.fixture(autouse=True)
def _keep_test_connection(monkeypatch):
    # The grant and account checks recycle stale connections; inside a test
    # transaction that would close the test's own connection.
    monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)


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
        other = Organization.objects.create(name="Invited Organization")
        org_membership = OrganizationMembership.no_workspace_objects.create(
            user=user, organization=other, is_active=True
        )
        other_workspace = Workspace.objects.create(
            name="Invited Workspace",
            organization=other,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=other_workspace,
            user=user,
            organization_membership=org_membership,
            is_active=True,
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
        session_hash=user.get_session_auth_hash(),
    )
    cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), CODE_TTL)
    return async_to_sync(provider.exchange_authorization_code)(CLIENT, code)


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

    @pytest.fixture
    def provider(self):
        provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
        async_to_sync(provider.register_client)(CLIENT)
        return provider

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

        # Non-canonical token spellings are rejected before decrypt or cache
        # lookup so revocation digests cannot be bypassed via base64 padding/stray bytes.
        assert _authenticate(kept) is not None
        assert _authenticate(f"{kept}!") is None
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
        failing = _FailOnceSetCache(_revoked_refresh_key(pair.refresh_token))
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

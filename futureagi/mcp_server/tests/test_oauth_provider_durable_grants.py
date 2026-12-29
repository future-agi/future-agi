"""The refresh grants of ``/token`` are recorded in PostgreSQL and only copied to
the cache.

The tests use the real ``/register``, ``/token`` and ``/revoke`` and then drop
exactly the cached keys they name, as an eviction would. Dropping more would make
a request fail for another reason.

``_earlier_release_pair`` builds a grant as the previous release left it: in the
cache only, with a grant id that is not a UUID.
"""

import asyncio
import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import ThreadSensitiveContext, async_to_sync, sync_to_async
from django.core.cache import cache
from django.db import OperationalError, connection, transaction
from django.db.models import F
from django.utils import timezone
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.waitlist import WaitlistSettings
from accounts.services.credentials_since_invite import _revoke_mcp_grant
from accounts.tests.waitlist_fixtures import reset_waitlist_settings_cache
from mcp_server import mcp_app, oauth_provider, oauth_utils
from mcp_server.models import (
    MCPConnection,
    MCPOAuthRefreshFamily,
    MCPOAuthRefreshToken,
)
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    ACCESS_TTL,
    CLIENT_META_PREFIX,
    CLIENT_OWNER_PREFIX,
    CLIENT_PREFIX,
    CLIENT_TTL,
    CODE_PREFIX,
    REFRESH_PREFIX,
    REFRESH_TTL,
    USER_GRANTS_INDEX_PREFIX,
    FutureAGIAccessToken,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
    _access_hash_key,
    _access_token_hash,
    _grant_index_add,
    _mark_grant_revoked,
    _renewing_refresh_key,
    _revoked_grant_key,
    _revoked_refresh_key,
    _spent_refresh_key,
)
from mcp_server.oauth_revocation import (
    invalidate_connections_for_api_key,
    revoke_mcp_oauth_grants,
)
from mcp_server.oauth_utils import (
    decrypt_oauth_token,
    generate_oauth_token,
    generate_refresh_token,
    hash_refresh_token,
)
from mcp_server.tests.test_oauth_grant_revocation import (
    PKCE_VERIFIER,
    PUBLIC_URL,
    REDIRECT_URI,
    _configure_mcp_apps,  # noqa: F401 - autouse fixture
    _FailOnKeyCache,
    _oauth_app,
    _post_revoke,
    _register_client,
    _seed_code,
)
from mcp_server.tests.test_oauth_refresh_families import (
    _create_client,
    _exchange_code,
    _post_refresh,
)

pytestmark = pytest.mark.django_db(transaction=True)

SCOPES = ["context", "evaluations"]


class _App:
    """One registered client and the requests it sends."""

    def __init__(self, http, registration):
        self.http = http
        self.registration = registration
        self.client_id = registration["client_id"]

    def seed_code(self, user, workspace):
        code = f"code-{uuid4().hex}"
        _seed_code(self.client_id, code, user, workspace, scopes=SCOPES)
        return code

    async def exchange(self, code):
        return await self._token(
            grant_type="authorization_code",
            code=code,
            redirect_uri=REDIRECT_URI,
            code_verifier=PKCE_VERIFIER,
        )

    async def authorize(self, user, workspace):
        response = await self.exchange(self.seed_code(user, workspace))
        assert response.status_code == 200, response.text
        return response.json()

    async def renew(self, refresh_token, **form):
        return await self._token(
            grant_type="refresh_token", refresh_token=refresh_token, **form
        )

    async def revoke(self, token, hint=None):
        return await _post_revoke(
            self.http, self.registration, token, token_type_hint=hint
        )

    async def _token(self, **form):
        return await self.http.post(
            "/token",
            data={
                "client_id": self.client_id,
                "client_secret": self.registration["client_secret"],
                **form,
            },
        )


@pytest.fixture
async def http(monkeypatch):
    transport = httpx.ASGITransport(
        app=_oauth_app(monkeypatch), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport, base_url=PUBLIC_URL) as client:
        yield client


@pytest.fixture
async def app(http):
    return _App(http, await _register_client(http))


def _refresh_key(token):
    return f"{REFRESH_PREFIX}{token}"


def _access_keys(token):
    return f"{ACCESS_PREFIX}{token}", _access_hash_key(_access_token_hash(token))


def _evict(*keys):
    # The rest of a key can be a token, so a failure names only the kind of entry.
    __tracebackhide__ = True
    for key in keys:
        evicted = cache.delete(key)
        assert evicted, f"no {key.partition(':')[0]} entry was cached"


def _keep_only_the_registration(client_id):
    keys = [
        f"{prefix}{client_id}"
        for prefix in (CLIENT_PREFIX, CLIENT_META_PREFIX, CLIENT_OWNER_PREFIX)
    ]
    kept = cache.get_many(keys)
    cache.clear()
    cache.set_many(kept, CLIENT_TTL)


async def _row(refresh_token):
    rows = MCPOAuthRefreshToken.objects.select_related("family").filter(
        token_hash=hash_refresh_token(refresh_token)
    )
    return await sync_to_async(rows.first)()


async def _connection(user, workspace):
    return await sync_to_async(MCPConnection.no_workspace_objects.get)(
        user=user, workspace=workspace, deleted=False
    )


async def _signs_in(access_token):
    def check():
        try:
            return mcp_app._authenticate_via_oauth(access_token) is not None
        finally:
            mcp_app._clear_context()

    return await sync_to_async(check)()


def _assert_refused(response):
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_grant"
    assert "access_token" not in response.json()


def _assert_scopes(pair, scopes):
    """The response, the tokens in it and their cached records all say ``scopes``."""
    assert pair["scope"] == " ".join(scopes)
    for prefix, token in (
        (ACCESS_PREFIX, pair["access_token"]),
        (REFRESH_PREFIX, pair["refresh_token"]),
    ):
        assert decrypt_oauth_token(token)["scope"] == scopes
        assert cache.get(f"{prefix}{token}")["scopes"] == scopes


@contextmanager
def _locked(queryset):
    """Keep the rows of ``queryset`` locked on a second database connection."""
    held, release = threading.Event(), threading.Event()

    def hold():
        try:
            with transaction.atomic():
                assert list(queryset.select_for_update())
                held.set()
                assert release.wait(timeout=30)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold)
        try:
            assert held.wait(timeout=10), "the rows were not locked"
            yield
        finally:
            release.set()
            holder.result(timeout=10)


@contextmanager
def _after_publishing(monkeypatch, step):
    """Run ``step`` right after the new pair was published."""
    publish = oauth_provider._commit_token_exchange

    def publish_then_step(**kwargs):
        publish(**kwargs)
        step()

    with monkeypatch.context() as patched:
        patched.setattr(oauth_provider, "_commit_token_exchange", publish_then_step)
        yield


def _fail_the_commit():
    """The foreign key of this row is checked when the transaction commits."""
    MCPOAuthRefreshToken.objects.create(
        family_id=uuid4(),
        token_hash=hash_refresh_token("no family"),
        expires_at=timezone.now(),
    )


@contextmanager
def _losing_the_entry(monkeypatch, refresh_token, lost):
    """Evict the token's cached entry now or, with ``while-publishing``, after the
    renewal has checked it and before it is consumed."""
    publish = oauth_provider._commit_token_exchange
    to_evict = [_refresh_key(refresh_token)]
    if lost == "before-the-request":
        _evict(to_evict.pop())

    def evict_then_publish(**kwargs):
        if to_evict:
            _evict(to_evict.pop())
        publish(**kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(oauth_provider, "_commit_token_exchange", evict_then_publish)
        yield


def _wait_until_a_statement_is_blocked():
    """Return once some statement waits for a lock. Runs on a thread of its own."""
    deadline = time.monotonic() + 10
    try:
        with connection.cursor() as cursor:
            while time.monotonic() < deadline:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
                if cursor.fetchone()[0]:
                    return
                time.sleep(0.02)
    finally:
        connection.close()
    raise AssertionError("no statement waited for a lock")


def _earlier_release_pair(client_id, user, workspace):
    connection_row, _ = MCPConnection.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        deleted=False,
        defaults={"organization": user.organization, "is_active": True},
    )
    grant_id = secrets.token_urlsafe(32)
    session_hash = user.get_session_auth_hash()
    generation = str(connection_row.oauth_generation)
    claims = {
        "user_id": user.id,
        "org_id": user.organization_id,
        "client_id": client_id,
        "scope": SCOPES,
        "session_hash": session_hash,
        "connection_id": connection_row.pk,
        "connection_generation": generation,
    }
    access_token, expires_at = generate_oauth_token(
        workspace_id=workspace.id, grant_id=grant_id, cache_backed=True, **claims
    )
    refresh_token = generate_refresh_token(**claims)
    record = {
        "client_id": client_id,
        "scopes": SCOPES,
        "user_id": str(user.id),
        "organization_id": str(user.organization_id),
        "workspace_id": str(workspace.id),
        "connection_id": str(connection_row.pk),
        "connection_generation": generation,
        "grant_id": grant_id,
    }
    access = FutureAGIAccessToken(
        token=access_token,
        expires_at=int(expires_at.timestamp()),
        cache_backed=True,
        refresh_token_hash=hash_refresh_token(refresh_token),
        **record,
    )
    refresh = FutureAGIRefreshToken(
        token=refresh_token,
        session_hash=session_hash,
        access_token_hash=_access_token_hash(access_token),
        access_expires_at=access.expires_at,
        **record,
    )
    access_key, access_hash_key = _access_keys(access_token)
    cache.set(access_key, access.model_dump(mode="json", exclude_none=True), ACCESS_TTL)
    cache.set(access_hash_key, True, ACCESS_TTL)
    cache.set(
        _refresh_key(refresh_token),
        refresh.model_dump(mode="json", exclude_none=True),
        REFRESH_TTL,
    )
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "grant_id": grant_id,
    }


async def _recorded_without_its_id(
    app, user, workspace, *, grant_id, scope=SCOPES, token_scope=SCOPES
):
    """A refresh token and its family as an earlier release records them for
    ``/mcp/oauth/token/``: the row does not hold the grant id that the token names."""
    connection_row = await _connection(user, workspace)
    refresh_token = generate_refresh_token(
        user_id=user.id,
        org_id=user.organization_id,
        client_id=app.client_id,
        scope=token_scope,
        session_hash=user.get_session_auth_hash(),
        grant_id=grant_id,
        connection_id=connection_row.pk,
        connection_generation=str(connection_row.oauth_generation),
    )

    def record():
        family = MCPOAuthRefreshFamily.objects.create(
            connection=connection_row, client_id=app.client_id, scope=scope
        )
        MCPOAuthRefreshToken.objects.create(
            family=family,
            token_hash=hash_refresh_token(refresh_token),
            expires_at=timezone.now() + timedelta(hours=1),
        )
        return family

    return refresh_token, await sync_to_async(record)()


def _mint_on_an_earlier_release(client_id, user):
    """A refresh token as the previous release mints it, without its grant id."""
    return generate_refresh_token(
        user_id=user.id,
        org_id=user.organization_id,
        client_id=client_id,
        scope=SCOPES,
        session_hash=user.get_session_auth_hash(),
    )


def _try_on_an_earlier_release(refresh_token, *, minutes_ago=0):
    """The spent record, which a pod of the previous release writes before the new
    pair. If it stops there, the token was not renewed."""
    entry = dict(cache.get(_refresh_key(refresh_token)))
    entry.pop("token")
    entry.pop("refresh_family_id", None)
    seconds_left = REFRESH_TTL - 60 * minutes_ago
    cache.set(_spent_refresh_key(refresh_token), entry, seconds_left)
    return entry


def _renew_on_an_earlier_release(refresh_token, successor, *, minutes_ago=0):
    """Rotate in the cache only, as a pod of the previous release does."""
    entry = _try_on_an_earlier_release(refresh_token, minutes_ago=minutes_ago)
    _evict(_refresh_key(refresh_token))
    _publish_on_an_earlier_release(entry, successor)


def _publish_on_an_earlier_release(entry, successor):
    """The last steps of that renewal. The index of the user's grants comes last."""
    cache.set(_refresh_key(successor), {**entry, "token": successor}, REFRESH_TTL)
    pair = {"grant_id": entry["grant_id"], "refresh_key": _refresh_key(successor)}
    user_index = f"{USER_GRANTS_INDEX_PREFIX}{entry['user_id']}"
    _grant_index_add(user_index, json.dumps(pair), REFRESH_TTL)


def _renews_on_an_earlier_release(refresh_token):
    """Whether a pod of the previous release would renew the token. It looks at the
    cached entry and at the markers written under the ids in that entry."""
    entry = cache.get(_refresh_key(refresh_token))
    return (
        entry is not None
        and cache.get(_revoked_refresh_key(refresh_token)) is None
        and cache.get(_revoked_grant_key(entry["grant_id"])) is None
    )


def _reminted(access_token, *, without=(), **changes):
    """The same access token with other contents."""
    payload = {**decrypt_oauth_token(access_token), **changes}
    for claim in without:
        payload.pop(claim, None)
    return oauth_utils._get_fernet().encrypt(json.dumps(payload).encode()).decode()


class _TwoMonthsLater(datetime):
    @classmethod
    def now(cls, tz=None):
        return super().now(tz) + timedelta(days=60)


class TestCacheEviction:
    async def test_only_the_unrevoked_grant_renews_after_its_entry_is_evicted(
        self, http, user, workspace
    ):
        kept = _App(http, await _register_client(http))
        ended = _App(http, await _register_client(http))
        kept_pair = await kept.authorize(user, workspace)
        ended_pair = await ended.authorize(user, workspace)

        revoked = await ended.revoke(ended_pair["refresh_token"], "refresh_token")
        assert revoked.status_code == 200, revoked.text
        _evict(_refresh_key(kept_pair["refresh_token"]))

        renewed = await kept.renew(kept_pair["refresh_token"])
        assert renewed.status_code == 200, renewed.text
        assert await _signs_in(renewed.json()["access_token"])
        _assert_refused(await ended.renew(ended_pair["refresh_token"]))

    async def test_revoked_grant_stays_refused_after_its_markers_are_evicted(
        self, app, user, workspace
    ):
        pair = await app.authorize(user, workspace)
        grant_id = decrypt_oauth_token(pair["access_token"])["grant_id"]
        assert (await app.revoke(pair["access_token"])).status_code == 200

        _evict(
            _revoked_refresh_key(pair["refresh_token"]), _revoked_grant_key(grant_id)
        )
        assert cache.get(_refresh_key(pair["refresh_token"])) is not None

        _assert_refused(await app.renew(pair["refresh_token"]))

    @pytest.mark.parametrize("expired", [False, True], ids=["valid", "expired"])
    async def test_replay_after_marker_loss_ends_the_grant(
        self, app, monkeypatch, user, workspace, expired
    ):
        first = (await app.authorize(user, workspace))["refresh_token"]
        renewed = await app.renew(first)
        assert renewed.status_code == 200, renewed.text
        newest = renewed.json()["refresh_token"]
        _evict(_spent_refresh_key(first))

        with monkeypatch.context() as clock:
            if expired:
                # The used token itself has expired, not only its row.
                clock.setattr(oauth_utils, "datetime", _TwoMonthsLater)
                assert decrypt_oauth_token(first) is None
            _assert_refused(await app.renew(first))

        _assert_refused(await app.renew(newest))
        assert (await _row(newest)).family.revoked_reason == "refresh_token_reuse"

    @pytest.mark.parametrize("record", ["cached", "evicted"])
    async def test_used_token_ends_the_grant_whatever_scope_it_asks_for(
        self, app, user, workspace, record
    ):
        """The endpoint compares the scopes before it renews anything, so the grant
        has to end while the token is loaded."""
        first = (await app.authorize(user, workspace))["refresh_token"]
        renewed = await app.renew(first)
        assert renewed.status_code == 200, renewed.text
        newest = renewed.json()["refresh_token"]
        if record == "evicted":
            _evict(_spent_refresh_key(first))

        used_again = await app.renew(first, scope="not-granted")

        assert used_again.status_code == 400, used_again.text
        assert "access_token" not in used_again.json()
        assert (await _row(newest)).family.revoked_reason == "refresh_token_reuse"
        _assert_refused(await app.renew(newest))
        assert not await _signs_in(renewed.json()["access_token"])

    async def test_loading_a_used_token_to_revoke_it_ends_nothing(
        self, app, user, workspace
    ):
        first = (await app.authorize(user, workspace))["refresh_token"]
        renewed = await app.renew(first)
        assert renewed.status_code == 200, renewed.text
        provider = FutureAGIOAuthProvider()
        client = await provider.get_client(app.client_id)

        loaded = await provider.load_refresh_token_to_revoke(client, first)
        assert loaded is not None and loaded.spent
        newest = await app.renew(renewed.json()["refresh_token"])
        assert newest.status_code == 200, newest.text

        await provider.revoke_token(loaded)
        _assert_refused(await app.renew(newest.json()["refresh_token"]))

    async def test_revoking_an_evicted_refresh_token_ends_its_access_token(
        self, app, user, workspace
    ):
        pair = await app.authorize(user, workspace)
        assert await _signs_in(pair["access_token"])
        _evict(_refresh_key(pair["refresh_token"]))

        revoked = await app.revoke(pair["refresh_token"], "refresh_token")

        assert revoked.status_code == 200, revoked.text
        assert not await _signs_in(pair["access_token"])

    @pytest.mark.parametrize("token", ["evicted", "expired", "earlier-release"])
    async def test_revoking_an_evicted_access_token_ends_its_refresh_token(
        self, app, user, workspace, token
    ):
        pair = await app.authorize(user, workspace)
        access_token = pair["access_token"]
        _evict(*_access_keys(access_token))
        an_hour_ago = timezone.now() - timedelta(seconds=ACCESS_TTL + 1)
        if token == "expired":
            access_token = _reminted(
                access_token,
                issued_at=an_hour_ago.isoformat(),
                expires_at=(an_hour_ago + timedelta(seconds=ACCESS_TTL)).isoformat(),
            )
            assert decrypt_oauth_token(access_token) is None
        elif token == "earlier-release":
            # Those name only the grant and the expiry.
            access_token = _reminted(
                access_token,
                without=("issued_at", "refresh_family_id"),
                expires_at=(an_hour_ago + timedelta(seconds=ACCESS_TTL)).isoformat(),
            )

        assert not await _signs_in(access_token)
        assert (await app.revoke(access_token, "access_token")).status_code == 200

        _assert_refused(await app.renew(pair["refresh_token"]))

    async def test_restored_grant_keeps_its_narrowed_scope(self, app, user, workspace):
        pair = await app.authorize(user, workspace)
        narrowed = await app.renew(pair["refresh_token"], scope="context")
        assert narrowed.status_code == 200, narrowed.text
        refresh_token = narrowed.json()["refresh_token"]
        _evict(_refresh_key(refresh_token))

        wider = await app.renew(refresh_token, scope=" ".join(SCOPES))
        assert wider.status_code == 400
        assert wider.json()["error"] == "invalid_scope"

        restored = await app.renew(refresh_token)
        assert restored.status_code == 200, restored.text
        assert restored.json()["scope"] == "context"

    async def test_second_authorization_keeps_the_first_grant(
        self, app, user, workspace
    ):
        first = await app.authorize(user, workspace)
        second = await app.authorize(user, workspace)
        _evict(_refresh_key(first["refresh_token"]))

        for pair in (first, second):
            renewed = await app.renew(pair["refresh_token"])
            assert renewed.status_code == 200, renewed.text
            assert await _signs_in(renewed.json()["access_token"])


class TestRows:
    async def test_rows_hold_only_hashes(self, app, user, workspace):
        first = (await app.authorize(user, workspace))["refresh_token"]
        renewed = await app.renew(first)
        assert renewed.status_code == 200, renewed.text

        def stored():
            rows = [
                *MCPOAuthRefreshFamily.objects.values(),
                *MCPOAuthRefreshToken.objects.values(),
                *MCPConnection.no_workspace_objects.values(),
            ]
            return json.dumps(rows, default=str)

        text = await sync_to_async(stored)()
        for refresh_token in (first, renewed.json()["refresh_token"]):
            assert hash_refresh_token(refresh_token) in text
            assert refresh_token not in text

    async def test_requested_scope_is_never_read_as_the_grant_id(
        self, app, user, workspace
    ):
        """The rows keep an earlier grant id next to the scopes. A requested scope
        that looks like one is left out, and no token carries it."""
        from mcp_server import provider_refresh_grants

        code = f"code-{uuid4().hex}"
        seeded = _seed_code(app.client_id, code, user, workspace)
        requested = {"scopes": [*SCOPES, "grant_id:other"]}
        entry = {**seeded.model_dump(mode="json"), **requested}
        cache.set(f"{CODE_PREFIX}{code}", entry, 600)
        response = await app.exchange(code)
        assert response.status_code == 200, response.text
        _assert_scopes(response.json(), SCOPES)
        refresh_token = response.json()["refresh_token"]

        stored = await sync_to_async(provider_refresh_grants.find)(
            token_hash=hash_refresh_token(refresh_token)
        )

        assert stored.grant_id == stored.family_id
        assert stored.scope == tuple(SCOPES)
        _evict(_refresh_key(refresh_token))
        renewed = await app.renew(refresh_token)
        assert renewed.status_code == 200, renewed.text
        _assert_scopes(renewed.json(), SCOPES)

    @pytest.mark.parametrize("entry", ["cached", "evicted"])
    async def test_token_that_holds_a_grant_id_as_scope_renews_without_it(
        self, app, user, workspace, entry
    ):
        """The family has no scope list, so only the token's own contents or its
        cached entry say what it may do."""
        issued = (await app.authorize(user, workspace))["refresh_token"]
        row = await _row(issued)
        scopes = [*SCOPES, "grant_id:other"]
        refresh_token = generate_refresh_token(
            user_id=user.id,
            org_id=user.organization_id,
            client_id=app.client_id,
            scope=scopes,
            session_hash=user.get_session_auth_hash(),
            grant_id=str(row.family_id),
            connection_id=row.family.connection_id,
            connection_generation="0",
        )

        def record():
            MCPOAuthRefreshFamily.objects.filter(pk=row.family_id).update(scope=None)
            MCPOAuthRefreshToken.objects.create(
                family=row.family,
                token_hash=hash_refresh_token(refresh_token),
                expires_at=row.expires_at,
            )

        await sync_to_async(record)()
        if entry == "cached":
            cached = {**cache.get(_refresh_key(issued)), "token": refresh_token}
            cached["scopes"] = scopes
            cache.set(_refresh_key(refresh_token), cached, REFRESH_TTL)

        refused = await app.renew(refresh_token, scope="grant_id:other")
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"] == "invalid_scope"

        renewed = await app.renew(refresh_token)
        assert renewed.status_code == 200, renewed.text
        _assert_scopes(renewed.json(), SCOPES)

    async def test_expired_row_is_refused(self, app, user, workspace):
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        row = MCPOAuthRefreshToken.objects.filter(
            token_hash=hash_refresh_token(refresh_token)
        )
        past = timezone.now() - timedelta(minutes=1)
        assert await sync_to_async(row.update)(expires_at=past) == 1

        _assert_refused(await app.renew(refresh_token))

    @pytest.mark.parametrize("case", ["no-row", "row-gone", "other-user"])
    async def test_token_the_rows_do_not_confirm_is_refused(
        self, app, user, workspace, case
    ):
        """A token that decrypts, or a cached copy of one, is not enough."""
        pair = await app.authorize(user, workspace)
        row = await _row(pair["refresh_token"])

        def mint(user_id):
            return generate_refresh_token(
                user_id=user_id,
                org_id=user.organization_id,
                client_id=app.client_id,
                scope=SCOPES,
                session_hash=user.get_session_auth_hash(),
                grant_id=str(row.family_id),
                connection_id=row.family.connection_id,
                connection_generation="0",
            )

        if case == "no-row":
            refresh_token = mint(user.id)
        elif case == "row-gone":
            refresh_token = pair["refresh_token"]
            await sync_to_async(row.family.delete)()
            assert cache.get(_refresh_key(refresh_token)) is not None
        else:
            refresh_token = mint(uuid4())
            await sync_to_async(MCPOAuthRefreshToken.objects.create)(
                family=row.family,
                token_hash=hash_refresh_token(refresh_token),
                expires_at=row.expires_at,
            )

        _assert_refused(await app.renew(refresh_token))

    async def test_revoking_an_unknown_token_answers_200(self, app, user, workspace):
        pair = await app.authorize(user, workspace)
        for hint in (None, "access_token", "refresh_token"):
            assert (await app.revoke("unknown-token", hint)).status_code == 200
        assert (await app.renew(pair["refresh_token"])).status_code == 200


class TestRefusedAfterCacheLoss:
    """The grant ended or lost its owner, then everything cached but the client's
    registration was lost."""

    def _change(self, case, user, workspace, settings):
        connection_row = MCPConnection.no_workspace_objects.get(
            user=user, workspace=workspace, deleted=False
        )
        if case == "connection-disabled":
            connection_row.is_active = False
            connection_row.save(update_fields=["is_active"])
        elif case == "connection-deleted":
            connection_row.delete()
        elif case == "key-deleted":
            connection_row.api_key.delete()
        elif case == "user-deactivated":
            user.is_active = False
            user.save(update_fields=["is_active"])
        elif case == "membership-removed":
            membership = OrganizationMembership.no_workspace_objects.get(
                user=user, organization=user.organization
            )
            membership.is_active = False
            membership.save(update_fields=["is_active"])
        elif case == "password-changed":
            user.set_password("another-password-123")
            user.save(update_fields=["password"])
        elif case == "waitlisted":
            settings.LAUNCH_WAITLIST_ENABLED = True
            settings.CLOUD_DEPLOYMENT = "US"
            WaitlistSettings.objects.update_or_create(pk=1, defaults={"enabled": True})
            Organization.objects.filter(pk=user.organization_id).update(
                waitlist_gated=True
            )

    @pytest.mark.parametrize(
        "case, status",
        [
            ("unchanged", 200),
            ("connection-disabled", 400),
            ("connection-deleted", 400),
            ("key-deleted", 400),
            ("user-deactivated", 400),
            ("membership-removed", 400),
            ("password-changed", 400),
            ("waitlisted", 400),
        ],
    )
    async def test_refused_after_cache_loss(
        self, app, settings, user, workspace, case, status
    ):
        def link_a_key():
            MCPConnection.no_workspace_objects.create(
                user=user,
                organization=user.organization,
                workspace=workspace,
                is_active=True,
                api_key=OrgApiKey.no_workspace_objects.create(
                    name="Linked key",
                    user=user,
                    organization=user.organization,
                    workspace=workspace,
                    type="mcp",
                ),
            )

        await sync_to_async(link_a_key)()
        pair = await app.authorize(user, workspace)

        await sync_to_async(self._change)(case, user, workspace, settings)
        _keep_only_the_registration(app.client_id)
        reset_waitlist_settings_cache()

        response = await app.renew(pair["refresh_token"])
        assert response.status_code == status, response.text
        if status == 400:
            _assert_refused(response)

    async def test_another_client_cannot_renew_it(self, http, app, user, workspace):
        other = _App(http, await _register_client(http))
        pair = await app.authorize(user, workspace)
        _evict(_refresh_key(pair["refresh_token"]))

        _assert_refused(await other.renew(pair["refresh_token"]))
        assert (await app.renew(pair["refresh_token"])).status_code == 200

    @pytest.mark.parametrize("evicted", [False, True], ids=["cached", "evicted"])
    async def test_generation_alone_ends_a_grant(self, app, user, workspace, evicted):
        pair = await app.authorize(user, workspace)
        connections = MCPConnection.no_workspace_objects.filter(user=user)
        raised = await sync_to_async(connections.update)(
            oauth_generation=F("oauth_generation") + 1
        )
        assert raised == 1
        if evicted:
            _evict(_refresh_key(pair["refresh_token"]))

        assert (await _row(pair["refresh_token"])).family.revoked_at is None
        assert not await _signs_in(pair["access_token"])
        _assert_refused(await app.renew(pair["refresh_token"]))


class TestFailuresKeepTheToken:
    @pytest.mark.parametrize("grant", ["recorded", "cache-only"])
    async def test_retry_works_after_a_failed_commit(
        self, app, monkeypatch, user, workspace, grant
    ):
        """The pair is published before the rows commit. If the commit fails, the
        entry was consumed but the token is still unused. It is put back for a token
        that has no row yet."""
        if grant == "recorded":
            refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        else:
            pair = await sync_to_async(_earlier_release_pair)(
                app.client_id, user, workspace
            )
            refresh_token = pair["refresh_token"]

        with _after_publishing(monkeypatch, _fail_the_commit):
            failed = await app.renew(refresh_token)

        assert failed.status_code >= 500
        assert cache.get(_spent_refresh_key(refresh_token)) is None
        assert cache.get(_renewing_refresh_key(refresh_token)) is not None
        row = await _row(refresh_token)
        if grant == "recorded":
            assert cache.get(_refresh_key(refresh_token)) is None
            assert row.used_at is None
        else:
            assert cache.get(_refresh_key(refresh_token)) is not None
            # Put back for a retry, not for another 30 days.
            seconds_left = oauth_provider._cached_seconds_left(
                _refresh_key(refresh_token)
            )
            assert oauth_provider.RENEWING_TTL == 60
            assert seconds_left is not None
            assert 0 < seconds_left <= oauth_provider.RENEWING_TTL
            assert row is None
        assert (await app.renew(refresh_token)).status_code == 200
        # The renewal that worked is over, so the used token now ends the grant.
        assert cache.get(_renewing_refresh_key(refresh_token)) is None
        _evict(_spent_refresh_key(refresh_token))
        _assert_refused(await app.renew(refresh_token))
        assert (await _row(refresh_token)).family.revoked_at is not None

    async def test_used_token_ends_the_grant_though_its_record_was_not_written(
        self, app, monkeypatch, user, workspace
    ):
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        spent_key = _spent_refresh_key(refresh_token)

        with monkeypatch.context() as outage:
            outage.setattr(oauth_provider, "cache", _FailOnKeyCache(spent_key))
            renewed = await app.renew(refresh_token)

        assert renewed.status_code == 200, renewed.text
        assert cache.get(spent_key) is None
        _assert_refused(await app.renew(refresh_token))
        _assert_refused(await app.renew(renewed.json()["refresh_token"]))

    @pytest.mark.parametrize("step", ["find", "rotate"])
    async def test_database_outage_keeps_the_token(
        self, app, monkeypatch, user, workspace, step
    ):
        from mcp_server import provider_refresh_grants

        refresh_token = (await app.authorize(user, workspace))["refresh_token"]

        def unavailable(**kwargs):
            raise OperationalError("server closed the connection unexpectedly")

        with monkeypatch.context() as outage:
            outage.setattr(provider_refresh_grants, step, unavailable)
            assert (await app.renew(refresh_token)).status_code >= 500

        assert (await app.renew(refresh_token)).status_code == 200

    async def test_failed_code_exchange_leaves_no_rows(
        self, app, monkeypatch, user, workspace
    ):
        code = app.seed_code(user, workspace)

        def unavailable(**kwargs):
            raise ConnectionError("cache unavailable")

        with monkeypatch.context() as outage:
            outage.setattr(oauth_provider, "_commit_token_exchange", unavailable)
            assert (await app.exchange(code)).status_code >= 500

        assert await sync_to_async(MCPOAuthRefreshFamily.objects.count)() == 0
        assert (await app.exchange(code)).status_code == 200
        assert await sync_to_async(MCPOAuthRefreshFamily.objects.count)() == 1

    async def test_locked_family_answers_5xx_quickly(self, app, user, workspace):
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        family = (await _row(refresh_token)).family

        with _locked(MCPOAuthRefreshFamily.objects.filter(pk=family.pk)):
            started = time.monotonic()
            blocked = await app.renew(refresh_token)
            waited = time.monotonic() - started

        assert blocked.status_code >= 500
        assert waited < 10
        assert (await app.renew(refresh_token)).status_code == 200

    @pytest.mark.parametrize("marker", ["grant", "token"])
    @pytest.mark.parametrize("entry", ["cached", "evicted"])
    async def test_revoke_with_a_cached_marker_waits_for_the_rows(
        self, app, user, workspace, marker, entry
    ):
        """A marker of an earlier release is not enough for /revoke to answer 200:
        it can be evicted, so the rows have to say it too."""
        pair = await app.authorize(user, workspace)
        refresh_token = pair["refresh_token"]
        family = (await _row(refresh_token)).family
        marker_key = (
            _revoked_grant_key(str(family.pk))
            if marker == "grant"
            else _revoked_refresh_key(refresh_token)
        )
        cache.set(marker_key, True, REFRESH_TTL)
        if entry == "evicted":
            _evict(_refresh_key(refresh_token))

        with _locked(MCPOAuthRefreshFamily.objects.filter(pk=family.pk)):
            started = time.monotonic()
            blocked = await app.revoke(refresh_token, "refresh_token")
            waited = time.monotonic() - started

        assert blocked.status_code >= 500
        assert waited < 10
        assert (await _row(refresh_token)).family.revoked_at is None

        retried = await app.revoke(refresh_token, "refresh_token")
        assert retried.status_code == 200, retried.text
        assert (await _row(refresh_token)).family.revoked_reason == "client_revoked"
        cache.delete_many([marker_key, _revoked_grant_key(str(family.pk))])
        _assert_refused(await app.renew(refresh_token))

    async def test_token_that_expires_during_a_lock_wait_is_refused(
        self, app, monkeypatch, user, workspace
    ):
        from mcp_server import provider_refresh_grants

        monkeypatch.setattr(provider_refresh_grants, "LOCK_WAIT", "20s")
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        row = await _row(refresh_token)

        def expire_now():
            try:
                return MCPOAuthRefreshToken.objects.filter(pk=row.pk).update(
                    expires_at=timezone.now()
                )
            finally:
                connection.close()

        # The renewal occupies the usual database thread, so the rest uses others.
        with _locked(MCPOAuthRefreshFamily.objects.filter(pk=row.family_id)):
            renewal = asyncio.create_task(app.renew(refresh_token))
            await asyncio.to_thread(_wait_until_a_statement_is_blocked)
            assert await asyncio.to_thread(expire_now) == 1

        _assert_refused(await renewal)
        assert (await _row(refresh_token)).used_at is None

    @pytest.mark.parametrize("evictions", [1, 100], ids=["once", "every-time"])
    async def test_entry_evicted_while_the_pair_is_published(
        self, app, monkeypatch, user, workspace, evictions
    ):
        """The entry goes away after the renewal checked it and before it is
        consumed. The token is still valid, so the answer is never a refusal."""
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        publish = oauth_provider._commit_token_exchange
        evicted = []

        def evict_then_publish(**kwargs):
            if len(evicted) < evictions:
                _evict(kwargs["grant_key"])
                evicted.append(kwargs["grant_key"])
            publish(**kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(
                oauth_provider, "_commit_token_exchange", evict_then_publish
            )
            renewed = await app.renew(refresh_token)

        if evictions > 1:
            assert renewed.status_code >= 500
            assert 1 < len(evicted) < evictions
            assert (await _row(refresh_token)).used_at is None
            assert cache.get(_spent_refresh_key(refresh_token)) is None
            renewed = await app.renew(refresh_token)

        assert renewed.status_code == 200, renewed.text
        assert await _signs_in(renewed.json()["access_token"])
        newest = await app.renew(renewed.json()["refresh_token"])
        assert newest.status_code == 200, newest.text

    async def test_locked_connection_answers_5xx_quickly(self, app, user, workspace):
        await app.authorize(user, workspace)
        connection_row = await _connection(user, workspace)
        code = app.seed_code(user, workspace)

        with _locked(MCPConnection._base_manager.filter(pk=connection_row.pk)):
            started = time.monotonic()
            blocked = await app.exchange(code)
            waited = time.monotonic() - started

        assert blocked.status_code >= 500
        assert waited < 10
        assert cache.get(f"{CODE_PREFIX}{code}") is not None
        assert (await app.exchange(code)).status_code == 200

    async def test_revoke_retry_finishes_after_a_cache_error(
        self, app, monkeypatch, user, workspace
    ):
        pair = await app.authorize(user, workspace)
        grant_key = _revoked_grant_key(
            decrypt_oauth_token(pair["access_token"])["grant_id"]
        )
        with monkeypatch.context() as outage:
            outage.setattr(oauth_provider, "cache", _FailOnKeyCache(grant_key))
            failed = await app.revoke(pair["refresh_token"], "refresh_token")
        assert failed.status_code >= 500
        # The rows were first, so the grant has already ended.
        assert (await _row(pair["refresh_token"])).family.revoked_at is not None

        retried = await app.revoke(pair["refresh_token"], "refresh_token")

        assert retried.status_code == 200, retried.text
        assert cache.get(grant_key) is not None
        assert cache.get(_refresh_key(pair["refresh_token"])) is None
        assert not await _signs_in(pair["access_token"])

    def test_revoking_inside_an_open_transaction(self, user, workspace):
        """The caller's connection stays open and its transaction decides."""
        provider = FutureAGIOAuthProvider()
        client = OAuthClientInformationFull(
            client_id=f"client-{uuid4().hex}", redirect_uris=[AnyUrl(REDIRECT_URI)]
        )
        async_to_sync(provider.register_client)(client)
        code = _seed_code(client.client_id, "code-open", user, workspace)
        issued = async_to_sync(provider.exchange_authorization_code)(client, code)
        access = async_to_sync(provider.load_access_token)(issued.access_token)
        family = MCPOAuthRefreshFamily.objects.filter(pk=access.refresh_family_id)

        with transaction.atomic():
            async_to_sync(provider.revoke_token)(access)
            assert family.count() == 1

        assert family.get().revoked_reason == "client_revoked"


@pytest.mark.parametrize("grant", ["recorded-and-evicted", "earlier-release"])
async def test_two_workers_yield_one_pair(app, monkeypatch, user, workspace, grant):
    """Two workers that both found the token usable produce one pair, and that
    pair keeps working."""
    if grant == "recorded-and-evicted":
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        _evict(_refresh_key(refresh_token))
    else:
        pair = await sync_to_async(_earlier_release_pair)(
            app.client_id, user, workspace
        )
        refresh_token = pair["refresh_token"]
    both_checked = threading.Barrier(2, timeout=5)
    check = oauth_provider._principal_is_active_on_fresh_connection

    def check_together(*args, **kwargs):
        active = check(*args, **kwargs)
        both_checked.wait()
        return active

    async def renew_on_its_own_worker():
        # A context of its own gives the request its own database thread.
        async with ThreadSensitiveContext():
            return await app.renew(refresh_token)

    with monkeypatch.context() as patched:
        patched.setattr(
            oauth_provider, "_principal_is_active_on_fresh_connection", check_together
        )
        responses = await asyncio.gather(
            renew_on_its_own_worker(), renew_on_its_own_worker()
        )

    winner, loser = sorted(responses, key=lambda response: response.status_code)
    assert winner.status_code == 200, winner.text
    _assert_refused(loser)
    assert (await app.renew(winner.json()["refresh_token"])).status_code == 200


@pytest.mark.parametrize(
    "grant, winner_runs",
    [
        ("recorded", "this-release"),
        ("recorded", "earlier-release"),
        ("cache-only", "this-release"),
        ("cache-only", "earlier-release"),
    ],
)
async def test_token_used_while_another_request_loads_it_keeps_the_new_pair(
    app, monkeypatch, user, workspace, grant, winner_runs
):
    """One request has read the row of an unused token but not yet the cache when
    another one renews it. The first is refused, and the new pair keeps working."""
    from mcp_server import provider_refresh_grants

    if grant == "recorded":
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
    else:
        pair = await sync_to_async(_earlier_release_pair)(
            app.client_id, user, workspace
        )
        refresh_token = pair["refresh_token"]
    find = provider_refresh_grants.find
    row_was_read, token_was_used = threading.Event(), threading.Event()

    def find_then_wait(*, token_hash):
        stored = find(token_hash=token_hash)
        if not row_was_read.is_set():
            row_was_read.set()
            assert token_was_used.wait(timeout=10), "the token was not used"
        return stored

    async def load_on_its_own_worker():
        # A context of its own gives the request its own database thread.
        async with ThreadSensitiveContext():
            return await app.renew(refresh_token)

    monkeypatch.setattr(provider_refresh_grants, "find", find_then_wait)
    loading = asyncio.create_task(load_on_its_own_worker())
    try:
        assert await asyncio.to_thread(row_was_read.wait, 10), "the row was not read"
        if winner_runs == "this-release":
            renewed = await app.renew(refresh_token)
            assert renewed.status_code == 200, renewed.text
            newest = renewed.json()["refresh_token"]
        else:
            newest = generate_refresh_token(
                user_id=user.id,
                org_id=user.organization_id,
                client_id=app.client_id,
                scope=SCOPES,
                session_hash=user.get_session_auth_hash(),
            )
            _renew_on_an_earlier_release(refresh_token, newest)
    finally:
        token_was_used.set()
        refused = await loading

    _assert_refused(refused)
    ended = MCPOAuthRefreshFamily.objects.filter(revoked_at__isnull=False)
    assert not await sync_to_async(ended.exists)()
    assert (await app.renew(newest)).status_code == 200

    # Sent once more, the token was used before the request: that ends the grant.
    _assert_refused(await app.renew(refresh_token))
    assert await sync_to_async(ended.count)() == 1


@pytest.mark.parametrize("grant", ["recorded", "cache-only", "tried-on-an-old-pod"])
@pytest.mark.parametrize("renewal", ["waits", "ends-meanwhile"])
async def test_token_sent_again_right_after_the_commit_keeps_the_new_pair(
    app, monkeypatch, user, workspace, grant, renewal
):
    """The rows are committed and say that the token is used, but its spent record is
    not written yet. A second request that arrives then is refused, and the new pair
    keeps working. ``ends-meanwhile``: the renewal writes the record and is over after
    the second request has read the row and before it reads the cache.
    ``tried-on-an-old-pod``: a pod of an earlier release wrote its own spent record
    and then failed to renew."""
    from mcp_server import provider_refresh_grants

    if grant == "cache-only":
        pair = await sync_to_async(_earlier_release_pair)(
            app.client_id, user, workspace
        )
        refresh_token = pair["refresh_token"]
    else:
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
    spent_key = _spent_refresh_key(refresh_token)
    left_behind = None
    if grant == "tried-on-an-old-pod":
        left_behind = dict(cache.get(_refresh_key(refresh_token)))
        del left_behind["token"], left_behind["refresh_family_id"]
        cache.set(spent_key, left_behind, REFRESH_TTL)
    find, rotate = provider_refresh_grants.find, provider_refresh_grants.rotate
    committed, go_on, over = threading.Event(), threading.Event(), threading.Event()
    found_used = []

    def rotate_then_wait(**kwargs):
        rotate(**kwargs)
        committed.set()
        assert go_on.wait(timeout=10), "the second request did not arrive"

    def find_after_the_commit(*, token_hash):
        stored = find(token_hash=token_hash)
        if committed.is_set():
            found_used.append(stored.used)
            if renewal == "ends-meanwhile":
                go_on.set()
                assert over.wait(timeout=10), "the renewal did not end"
        return stored

    async def renew_on_its_own_worker():
        # A context of its own gives the request its own database thread.
        async with ThreadSensitiveContext():
            return await app.renew(refresh_token)

    with monkeypatch.context() as patched:
        patched.setattr(provider_refresh_grants, "rotate", rotate_then_wait)
        patched.setattr(provider_refresh_grants, "find", find_after_the_commit)
        renewing = asyncio.create_task(renew_on_its_own_worker())
        renewing.add_done_callback(lambda _: over.set())
        try:
            assert await asyncio.to_thread(committed.wait, 10), "not committed"
            assert cache.get(spent_key) == left_behind
            second = await app.renew(refresh_token)
            if renewal == "waits":
                assert cache.get(spent_key) == left_behind
        finally:
            go_on.set()
            renewed = await renewing

    assert found_used == [True]
    _assert_refused(second)
    assert renewed.status_code == 200, renewed.text
    ended = MCPOAuthRefreshFamily.objects.filter(revoked_at__isnull=False)
    assert not await sync_to_async(ended.exists)()
    assert await _signs_in(renewed.json()["access_token"])
    newest = await app.renew(renewed.json()["refresh_token"])
    assert newest.status_code == 200, newest.text

    # The renewal is over. Sent once more, the token ends the grant, also without its
    # spent record.
    _evict(spent_key)
    _assert_refused(await app.renew(refresh_token))
    assert await sync_to_async(ended.count)() == 1
    _assert_refused(await app.renew(newest.json()["refresh_token"]))


def test_a_grant_id_always_names_the_same_family():
    """Every pod has to arrive at the same family, so these values are fixed."""
    from mcp_server.provider_refresh_grants import family_id_for

    recorded = str(uuid4())
    assert family_id_for(recorded) == recorded
    assert (
        family_id_for("grant-of-an-earlier-release")
        == "4293d903-ad6f-5b6b-a6b1-e49c6b1de411"
    )
    assert family_id_for(None) != family_id_for(None)


@pytest.fixture
async def pair(app, user, workspace):
    return await sync_to_async(_earlier_release_pair)(app.client_id, user, workspace)


class TestNextToTheOlderEndpoint:
    """``/mcp/oauth/token/`` records its refresh tokens in the same rows. It knows
    nothing of the grant ids that ``/token`` uses, unless a token has one already."""

    @pytest.fixture
    async def credentials(self, app, user, workspace, pair):
        """The client as that endpoint knows it, with the token of ``pair`` stored
        on the connection."""
        stored = MCPConnection.no_workspace_objects.filter(
            user=user, workspace=workspace
        )
        await sync_to_async(stored.update)(
            oauth_refresh_token_encrypted=pair["refresh_token"]
        )
        return await sync_to_async(_create_client)(app.client_id)

    @pytest.mark.parametrize("cached", [True, False], ids=["cached", "evicted"])
    async def test_grant_first_renewed_there_renews_here(
        self, app, pair, credentials, cached
    ):
        if not cached:
            _evict(_refresh_key(pair["refresh_token"]))
        refresh_token = pair["refresh_token"]
        # The second renewal reads the scopes from the row the first one wrote.
        for _ in range(2):
            there = await sync_to_async(_post_refresh)(*credentials, refresh_token)
            assert there.status_code == 200, there.data
            assert there.data["scope"] == ",".join(SCOPES)
            for token in (there.data["access_token"], there.data["refresh_token"]):
                assert decrypt_oauth_token(token)["scope"] == SCOPES
            refresh_token = there.data["refresh_token"]
        family = (await _row(refresh_token)).family
        kept = [f"grant_id:{pair['grant_id']}"] if cached else []
        assert family.scope == [*SCOPES, *kept]
        assert cache.get(_refresh_key(refresh_token)) is None

        here = await app.renew(refresh_token)

        assert here.status_code == 200, here.text
        _assert_scopes(here.json(), SCOPES)
        newest = here.json()["refresh_token"]
        contents = decrypt_oauth_token(newest)
        assert contents["grant_id"] == (pair["grant_id"] if cached else str(family.pk))
        assert (await _row(newest)).family_id == family.pk
        _evict(_refresh_key(newest))
        assert (await app.renew(newest)).status_code == 200

    @pytest.mark.parametrize(
        "named, scope",
        [(True, SCOPES), (True, None), (False, SCOPES)],
        ids=["named-by-the-token", "no-scope-list", "not-named"],
    )
    async def test_grant_recorded_there_without_its_id_renews_here(
        self, app, user, workspace, pair, named, scope
    ):
        """A row of an earlier release does not hold the grant id. If the token names
        one, its first renewal here adds it to the row."""
        refresh_token, family = await _recorded_without_its_id(
            app,
            user,
            workspace,
            grant_id=pair["grant_id"] if named else None,
            scope=scope,
        )

        renewed = await app.renew(refresh_token)

        assert renewed.status_code == 200, renewed.text
        _assert_scopes(renewed.json(), SCOPES)
        newest = renewed.json()["refresh_token"]
        grant_id = pair["grant_id"] if named else str(family.pk)
        assert decrypt_oauth_token(newest)["grant_id"] == grant_id
        await sync_to_async(family.refresh_from_db)()
        assert family.scope == ([*SCOPES, f"grant_id:{grant_id}"] if named else SCOPES)
        _evict(_refresh_key(newest))
        assert (await app.renew(newest)).status_code == 200

    async def test_grant_recorded_there_without_its_id_ends_here(
        self, app, user, workspace, pair
    ):
        """Ending it with a token that names the grant id reaches everything issued
        under that id, also if the token was never renewed here."""
        refresh_token, _ = await _recorded_without_its_id(
            app, user, workspace, grant_id=pair["grant_id"]
        )
        assert await _signs_in(pair["access_token"])

        revoked = await app.revoke(refresh_token, "refresh_token")

        assert revoked.status_code == 200, revoked.text
        assert cache.get(_revoked_grant_key(pair["grant_id"])) is not None
        assert not await _signs_in(pair["access_token"])

    async def test_token_that_holds_a_grant_id_as_scope_renews_there_without_it(
        self, app, user, workspace, pair, credentials
    ):
        """Without a scope list in the row, the scopes come from the token. If it
        names a grant id, the row takes that too."""
        refresh_token, family = await _recorded_without_its_id(
            app,
            user,
            workspace,
            grant_id=pair["grant_id"],
            scope=None,
            token_scope=[*SCOPES, "grant_id:other"],
        )

        there = await sync_to_async(_post_refresh)(*credentials, refresh_token)

        assert there.status_code == 200, there.data
        assert there.data["scope"] == ",".join(SCOPES)
        for token in (there.data["access_token"], there.data["refresh_token"]):
            assert decrypt_oauth_token(token)["scope"] == SCOPES
        await sync_to_async(family.refresh_from_db)()
        assert family.scope == [*SCOPES, f"grant_id:{pair['grant_id']}"]

    async def test_access_token_issued_there_ends_the_grant_here(
        self, app, pair, credentials
    ):
        """It names its family but not the grant id, which only the row holds."""
        first = pair["refresh_token"]
        there = await sync_to_async(_post_refresh)(*credentials, first)
        assert there.status_code == 200, there.data
        assert "grant_id" not in decrypt_oauth_token(there.data["access_token"])

        revoked = await app.revoke(there.data["access_token"], "access_token")

        assert revoked.status_code == 200, revoked.text
        assert cache.get(_revoked_grant_key(pair["grant_id"])) is not None
        assert not await _signs_in(pair["access_token"])
        _assert_refused(await app.renew(there.data["refresh_token"]))

    async def test_replaced_grant_keeps_its_access_tokens_until_a_token_is_used_twice(
        self, user, workspace, pair, credentials
    ):
        """A new authorization there ends the refresh tokens of the earlier one, not
        its access tokens. So it writes no marker, and the second use does."""
        first = pair["refresh_token"]
        grant_marker = _revoked_grant_key(pair["grant_id"])
        there = await sync_to_async(_post_refresh)(*credentials, first)
        assert there.status_code == 200, there.data

        await sync_to_async(_exchange_code)(user, workspace, *credentials)
        assert (await _row(first)).family.revoked_reason == "superseded"
        assert cache.get(grant_marker) is None
        assert await _signs_in(pair["access_token"])

        again = await sync_to_async(_post_refresh)(*credentials, first)
        assert again.status_code == 400, again.data
        assert cache.get(grant_marker) is not None
        assert not await _signs_in(pair["access_token"])

    async def test_token_used_twice_there_ends_the_grant_everywhere(
        self, app, pair, credentials
    ):
        first = pair["refresh_token"]
        there = await sync_to_async(_post_refresh)(*credentials, first)
        assert there.status_code == 200, there.data
        assert await _signs_in(pair["access_token"])

        again = await sync_to_async(_post_refresh)(*credentials, first)

        assert again.status_code == 400, again.data
        assert cache.get(_revoked_grant_key(pair["grant_id"])) is not None
        assert not await _signs_in(pair["access_token"])
        _assert_refused(await app.renew(there.data["refresh_token"]))

    async def test_requested_scope_is_never_read_as_the_grant_id(
        self, user, workspace, credentials
    ):
        issued = await sync_to_async(_exchange_code)(
            user, workspace, *credentials, scope=[*SCOPES, "grant_id:other"]
        )

        assert issued["scope"] == ",".join(SCOPES)
        for token in (issued["access_token"], issued["refresh_token"]):
            assert decrypt_oauth_token(token)["scope"] == SCOPES
        assert (await _row(issued["refresh_token"])).family.scope == SCOPES


class TestNextToAnEarlierRelease:
    @pytest.fixture
    async def renewed(self, app, pair):
        """The newest refresh token of a grant after its first renewal here."""
        response = await app.renew(pair["refresh_token"])
        assert response.status_code == 200, response.text
        return response.json()["refresh_token"]

    @pytest.mark.parametrize(
        "sent_to, reason",
        [("token", "refresh_token_reuse"), ("revoke", "client_revoked")],
    )
    async def test_recorded_on_first_renewal(self, app, pair, renewed, sent_to, reason):
        """The rows keep the id the earlier release gave the grant. Ending the
        grant from its row alone therefore reaches everything issued under that id,
        on pods of both releases."""
        first = pair["refresh_token"]
        grant_marker = _revoked_grant_key(pair["grant_id"])
        _evict(_spent_refresh_key(first))
        assert cache.get(grant_marker) is None
        assert _renews_on_an_earlier_release(renewed)
        assert await _signs_in(pair["access_token"])

        if sent_to == "token":
            _assert_refused(await app.renew(first))
        else:
            assert (await app.revoke(first, "refresh_token")).status_code == 200

        assert cache.get(grant_marker) is not None
        assert not _renews_on_an_earlier_release(renewed)
        assert not await _signs_in(pair["access_token"])
        _assert_refused(await app.renew(renewed))
        assert (await _row(renewed)).family.revoked_reason == reason

    async def test_renewed_grant_keeps_its_id_and_scope_after_an_eviction(
        self, app, pair, renewed
    ):
        _evict(_refresh_key(renewed))

        response = await app.renew(renewed)

        assert response.status_code == 200, response.text
        assert response.json()["scope"] == " ".join(SCOPES)
        contents = decrypt_oauth_token(response.json()["refresh_token"])
        assert contents["grant_id"] == pair["grant_id"]
        assert contents["scope"] == SCOPES

    @pytest.mark.parametrize("renewal", ["succeeds", "fails"])
    async def test_revoked_during_its_first_renewal(
        self, app, monkeypatch, pair, renewal
    ):
        """Until that renewal commits, nobody else sees its rows, and the cached
        entry is consumed already. /revoke still finds the token, waits for the rows
        and ends the grant."""
        from mcp_server import provider_refresh_grants

        monkeypatch.setattr(provider_refresh_grants, "LOCK_WAIT", "20s")
        first = pair["refresh_token"]
        published, revoke_waits = threading.Event(), threading.Event()

        def hold_the_commit():
            published.set()
            assert revoke_waits.wait(timeout=15), "nothing waited for the renewal"
            if renewal == "fails":
                raise ConnectionError("cache unavailable")

        async def on_its_own_worker(request):
            # A context of its own gives the request its own database thread.
            async with ThreadSensitiveContext():
                return await request

        with _after_publishing(monkeypatch, hold_the_commit):
            renewing = asyncio.create_task(on_its_own_worker(app.renew(first)))
            try:
                assert await asyncio.to_thread(published.wait, 10), "not published"
                revoking = asyncio.create_task(
                    on_its_own_worker(app.revoke(first, "refresh_token"))
                )
                await asyncio.to_thread(_wait_until_a_statement_is_blocked)
            finally:
                revoke_waits.set()
            renewed, revoked = await asyncio.gather(renewing, revoking)

        assert revoked.status_code == 200, revoked.text
        family = await sync_to_async(MCPOAuthRefreshFamily.objects.get)()
        assert family.revoked_reason == "client_revoked"
        if renewal == "fails":
            assert renewed.status_code >= 500
            _assert_refused(await app.renew(first))
            return
        assert renewed.status_code == 200, renewed.text
        assert not await _signs_in(renewed.json()["access_token"])
        _assert_refused(await app.renew(renewed.json()["refresh_token"]))

    async def test_rotated_by_an_old_pod_rejoins_its_family(self, app, user, renewed):
        successor = generate_refresh_token(
            user_id=user.id,
            org_id=user.organization_id,
            client_id=app.client_id,
            scope=SCOPES,
            session_hash=user.get_session_auth_hash(),
        )
        _renew_on_an_earlier_release(renewed, successor)

        assert (await app.renew(successor)).status_code == 200

        assert await sync_to_async(MCPOAuthRefreshFamily.objects.count)() == 1
        older = await _row(renewed)
        assert older.used_at is not None
        assert (await _row(successor)).family_id == older.family_id

    async def test_marker_of_one_token_ends_the_whole_grant(self, app, pair, renewed):
        """An old pod marks the token first and the grant next, and can fail in
        between. Copying the first marker to the rows writes the second."""
        cache.set(_revoked_refresh_key(renewed), True, REFRESH_TTL)
        assert await _signs_in(pair["access_token"])

        _assert_refused(await app.renew(renewed))

        assert (await _row(renewed)).family.revoked_at is not None
        assert cache.get(_revoked_grant_key(pair["grant_id"])) is not None
        assert not await _signs_in(pair["access_token"])

    async def test_revoked_on_an_old_pod(self, app, pair, renewed):
        _mark_grant_revoked(pair["grant_id"])
        _evict(_refresh_key(renewed))

        _assert_refused(await app.renew(renewed))
        assert (await _row(renewed)).family.revoked_at is not None

        _evict(_revoked_grant_key(pair["grant_id"]))
        _assert_refused(await app.renew(renewed))

    async def test_revoked_on_an_old_pod_before_it_was_recorded(self, app, pair):
        _mark_grant_revoked(pair["grant_id"])
        _assert_refused(await app.renew(pair["refresh_token"]))

        _evict(_revoked_grant_key(pair["grant_id"]))
        assert cache.get(_refresh_key(pair["refresh_token"])) is not None
        _assert_refused(await app.renew(pair["refresh_token"]))
        family = await sync_to_async(MCPOAuthRefreshFamily.objects.get)()
        assert family.revoked_at is not None

    @pytest.mark.parametrize("ended_by", ["access-token", "older-refresh-token"])
    async def test_ended_before_it_was_recorded(self, app, user, pair, ended_by):
        refresh_token = pair["refresh_token"]
        if ended_by == "access-token":
            assert (await app.revoke(pair["access_token"])).status_code == 200
            _evict(_revoked_refresh_key(refresh_token))
        else:
            successor = generate_refresh_token(
                user_id=user.id,
                org_id=user.organization_id,
                client_id=app.client_id,
                scope=SCOPES,
                session_hash=user.get_session_auth_hash(),
            )
            _renew_on_an_earlier_release(refresh_token, successor)
            _assert_refused(await app.renew(refresh_token))
            _evict(_spent_refresh_key(refresh_token))
            refresh_token = successor
        _evict(_revoked_grant_key(pair["grant_id"]))
        assert cache.get(_refresh_key(refresh_token)) is not None

        _assert_refused(await app.renew(refresh_token))

    async def test_first_renewal_with_a_locked_connection(
        self, app, user, workspace, pair
    ):
        connection_row = await _connection(user, workspace)

        with _locked(MCPConnection._base_manager.filter(pk=connection_row.pk)):
            started = time.monotonic()
            blocked = await app.renew(pair["refresh_token"])
            waited = time.monotonic() - started

        assert blocked.status_code >= 500
        assert waited < 10
        # The entry is still the only copy of this grant.
        assert cache.get(_refresh_key(pair["refresh_token"])) is not None
        assert (await app.renew(pair["refresh_token"])).status_code == 200

    @pytest.mark.parametrize("revoked", [False, True], ids=["live", "revoked"])
    async def test_first_renewal_survives_a_late_cache_error(
        self, app, monkeypatch, pair, revoked
    ):
        def fail_late():
            if revoked:
                _mark_grant_revoked(pair["grant_id"])
            raise ConnectionError("cache unavailable")

        with _after_publishing(monkeypatch, fail_late):
            failed = await app.renew(pair["refresh_token"])

        assert failed.status_code >= 500
        entry = cache.get(_refresh_key(pair["refresh_token"]))
        if revoked:
            assert entry is None
            return
        assert entry is not None
        assert (await app.renew(pair["refresh_token"])).status_code == 200

    @pytest.mark.parametrize("issued_by", ["earlier-release", "this-release"])
    @pytest.mark.parametrize(
        "ended_by",
        ["connection-switched-off", "key-deleted", "user-revoked", "account-review"],
    )
    async def test_ended_in_its_rows_reaches_an_earlier_release(
        self, app, user, workspace, pair, renewed, issued_by, ended_by
    ):
        """What ends the grants of a connection writes only the rows. Pods of the
        earlier release, and the access tokens it issued, need the cached marker. It
        is written once the change is committed. The id of a grant that was issued
        here is the id of its family, and the rows do not name it separately."""
        if issued_by == "earlier-release":
            access_token, refresh_token = pair["access_token"], renewed
            grant_id = pair["grant_id"]
        else:
            issued = await app.authorize(user, workspace)
            access_token = issued["access_token"]
            refresh_token = issued["refresh_token"]
            family = (await _row(refresh_token)).family
            assert family.scope == SCOPES
            grant_id = str(family.pk)
            assert cache.get(_refresh_key(refresh_token))["grant_id"] == grant_id
        grant_marker = _revoked_grant_key(grant_id)

        def end():
            connection_row = MCPConnection.no_workspace_objects.get(
                user=user, workspace=workspace, deleted=False
            )
            if ended_by == "connection-switched-off":
                connection_row.is_active = False
                connection_row.save(update_fields=["is_active"])
            elif ended_by == "key-deleted":
                connection_row.api_key = OrgApiKey.no_workspace_objects.create(
                    name="Linked key",
                    user=user,
                    organization=user.organization,
                    workspace=workspace,
                    type="mcp",
                )
                connection_row.save(update_fields=["api_key"])
                invalidate_connections_for_api_key(connection_row.api_key.pk)
            elif ended_by == "user-revoked":
                # Without the cached index of the user's grants, only the rows
                # name this one.
                _evict(f"{USER_GRANTS_INDEX_PREFIX}{user.id}")
                revoke_mcp_oauth_grants(user_id=user.id)
            else:
                # Only clients of the older endpoint are listed there.
                _create_client(app.client_id)
                assert _revoke_mcp_grant(connection_row.pk)

        def end_and_commit():
            with transaction.atomic():
                end()
                assert cache.get(grant_marker) is None

        assert _renews_on_an_earlier_release(refresh_token)
        assert await _signs_in(access_token)

        await sync_to_async(end_and_commit)()

        assert (await _row(refresh_token)).family.revoked_at is not None
        assert cache.get(grant_marker) is not None
        assert not _renews_on_an_earlier_release(refresh_token)
        assert not await _signs_in(access_token)
        _assert_refused(await app.renew(refresh_token))

    async def test_change_that_is_rolled_back_ends_nothing(
        self, app, user, workspace, pair, renewed
    ):
        issued = (await app.authorize(user, workspace))["refresh_token"]

        def switch_off_and_roll_back():
            with transaction.atomic():
                connection_row = MCPConnection.no_workspace_objects.get(
                    user=user, workspace=workspace, deleted=False
                )
                connection_row.is_active = False
                connection_row.save(update_fields=["is_active"])
                transaction.set_rollback(True)

        await sync_to_async(switch_off_and_roll_back)()

        assert cache.get(_revoked_grant_key(pair["grant_id"])) is None
        for refresh_token in (renewed, issued):
            assert _renews_on_an_earlier_release(refresh_token)
            assert (await app.renew(refresh_token)).status_code == 200

    async def test_connection_switched_off_and_on(self, app, user, workspace, pair):
        def switch():
            connection_row = MCPConnection.no_workspace_objects.get(
                user=user, workspace=workspace, deleted=False
            )
            for active in (False, True):
                connection_row.is_active = active
                connection_row.save(update_fields=["is_active"])

        await sync_to_async(switch)()

        _assert_refused(await app.renew(pair["refresh_token"]))
        live = MCPOAuthRefreshFamily.objects.filter(revoked_at__isnull=True)
        assert not await sync_to_async(live.exists)()

    @pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "cache-only"])
    async def test_consumed_by_an_old_pod_is_not_rotated_again(
        self, app, user, workspace, pair, recorded
    ):
        """Another pod consumed the token after this one had loaded it."""
        if recorded:
            refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        else:
            refresh_token = pair["refresh_token"]
        provider = FutureAGIOAuthProvider()
        client = await provider.get_client(app.client_id)
        loaded = await provider.load_refresh_token(client, refresh_token)
        assert loaded is not None and not loaded.spent

        successor = _mint_on_an_earlier_release(app.client_id, user)
        _renew_on_an_earlier_release(refresh_token, successor)

        with pytest.raises(TokenError) as refused:
            await provider.exchange_refresh_token(client, loaded, SCOPES)
        assert refused.value.error == "invalid_grant"
        assert (await app.renew(successor)).status_code == 200

    @pytest.mark.parametrize("lost", ["before-the-request", "while-publishing"])
    async def test_token_an_old_pod_failed_to_renew_outlives_its_entry(
        self, app, monkeypatch, user, workspace, lost
    ):
        """An old pod writes its spent record before the new pair. If it stopped
        there, the row still says unused, and losing the cached entry does not change
        that."""
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        _try_on_an_earlier_release(refresh_token, minutes_ago=2)

        with _losing_the_entry(monkeypatch, refresh_token, lost):
            renewed = await app.renew(refresh_token)

        assert renewed.status_code == 200, renewed.text
        assert await _signs_in(renewed.json()["access_token"])
        assert (await _row(refresh_token)).family.revoked_at is None
        newest = await app.renew(renewed.json()["refresh_token"])
        assert newest.status_code == 200, newest.text

        # The renewal here went through, so one more use ends the grant.
        _assert_refused(await app.renew(refresh_token))
        family = (await _row(refresh_token)).family
        assert family.revoked_reason == "refresh_token_reuse"
        _assert_refused(await app.renew(newest.json()["refresh_token"]))

    @pytest.mark.parametrize("lost", ["before-the-request", "while-publishing"])
    async def test_token_an_old_pod_may_still_renew_is_kept(
        self, app, monkeypatch, user, workspace, lost
    ):
        """The spent record is new and no pair is there yet. The answer is a server
        error, which costs neither the token nor the grant."""
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        _try_on_an_earlier_release(refresh_token)

        with _losing_the_entry(monkeypatch, refresh_token, lost):
            undecided = await app.renew(refresh_token)

        assert undecided.status_code >= 500
        row = await _row(refresh_token)
        assert row.used_at is None
        assert row.family.revoked_at is None

        assert cache.touch(_spent_refresh_key(refresh_token), REFRESH_TTL - 120)
        assert (await app.renew(refresh_token)).status_code == 200

    async def test_token_an_old_pod_tries_to_renew_during_the_load_is_kept(
        self, app, monkeypatch, user, workspace
    ):
        """The old pod starts after this request has read the row, and then fails."""
        from mcp_server import provider_refresh_grants

        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        find = provider_refresh_grants.find

        def find_then_try(*, token_hash):
            stored = find(token_hash=token_hash)
            _try_on_an_earlier_release(refresh_token)
            _evict(_refresh_key(refresh_token))
            return stored

        with monkeypatch.context() as patched:
            patched.setattr(provider_refresh_grants, "find", find_then_try)
            undecided = await app.renew(refresh_token)

        assert undecided.status_code >= 500
        row = await _row(refresh_token)
        assert row.used_at is None
        assert row.family.revoked_at is None

    @pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "cache-only"])
    async def test_old_pod_that_ends_its_renewal_during_the_load_keeps_its_pair(
        self, app, monkeypatch, user, workspace, pair, recorded
    ):
        """Its spent record is there when this request starts, the new pair is not.
        So the token was sent twice at the same time and not used before."""
        from mcp_server import provider_refresh_grants

        if recorded:
            refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        else:
            refresh_token = pair["refresh_token"]
        successor = _mint_on_an_earlier_release(app.client_id, user)
        entry = _try_on_an_earlier_release(refresh_token)
        _evict(_refresh_key(refresh_token))
        find = provider_refresh_grants.find

        def find_then_publish(*, token_hash):
            stored = find(token_hash=token_hash)
            _publish_on_an_earlier_release(entry, successor)
            return stored

        with monkeypatch.context() as patched:
            patched.setattr(provider_refresh_grants, "find", find_then_publish)
            _assert_refused(await app.renew(refresh_token))

        ended = MCPOAuthRefreshFamily.objects.filter(revoked_at__isnull=False)
        assert not await sync_to_async(ended.exists)()
        assert (await app.renew(successor)).status_code == 200

    async def test_token_sent_again_before_its_first_renewal_commits_keeps_the_pair(
        self, app, monkeypatch, pair
    ):
        """An old pod failed to renew the token and left its spent record. The first
        renewal here has published the new pair and not committed its rows yet."""
        first = pair["refresh_token"]
        _try_on_an_earlier_release(first, minutes_ago=2)
        published, go_on = threading.Event(), threading.Event()

        def hold_the_commit():
            published.set()
            assert go_on.wait(timeout=10), "the second request did not arrive"

        async def renew_on_its_own_worker():
            # A context of its own gives the request its own database thread.
            async with ThreadSensitiveContext():
                return await app.renew(first)

        with _after_publishing(monkeypatch, hold_the_commit):
            renewing = asyncio.create_task(renew_on_its_own_worker())
            try:
                assert await asyncio.to_thread(published.wait, 10), "not published"
                second = await app.renew(first)
            finally:
                go_on.set()
                renewed = await renewing

        _assert_refused(second)
        assert renewed.status_code == 200, renewed.text
        newest = await app.renew(renewed.json()["refresh_token"])
        assert newest.status_code == 200, newest.text

    async def test_failed_renewal_leaves_an_entry_that_an_old_pod_consumed(
        self, app, monkeypatch, pair
    ):
        """A renewal fails here before it publishes, while an old pod is renewing the
        token. Putting the entry back would let the token renew a second time."""
        from mcp_server import provider_refresh_grants

        refresh_token = pair["refresh_token"]

        def fail_next_to_an_old_pod(**kwargs):
            _try_on_an_earlier_release(refresh_token)
            _evict(_refresh_key(refresh_token))
            raise ConnectionError("cache unavailable")

        with monkeypatch.context() as patched:
            patched.setattr(provider_refresh_grants, "rotate", fail_next_to_an_old_pod)
            failed = await app.renew(refresh_token)

        assert failed.status_code >= 500
        assert cache.get(_refresh_key(refresh_token)) is None

    @pytest.mark.parametrize("fails", ["before-publishing", "after-publishing"])
    @pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "cache-only"])
    async def test_failed_renewal_keeps_the_pair_of_an_old_pod(
        self, app, monkeypatch, user, workspace, pair, recorded, fails
    ):
        """An old pod renews the token while a renewal here is about to publish its own
        pair and then fails. The old pod's pair is the only one that keeps working, and
        the token does not come back next to it."""
        if recorded:
            refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        else:
            refresh_token = pair["refresh_token"]
        successor = _mint_on_an_earlier_release(app.client_id, user)
        publish = oauth_provider._commit_token_exchange
        entry = dict(cache.get(_refresh_key(refresh_token)))
        entry.pop("token")
        entry.pop("refresh_family_id", None)
        if recorded:
            # The old pod has consumed the entry and written nothing else yet.
            _evict(_refresh_key(refresh_token))
        published_here = []

        def publish_next_to_an_old_pod(**kwargs):
            if fails == "after-publishing":
                publish(**kwargs)
                published_here.append(kwargs["refresh"].token)
            elif not recorded:
                _evict(_refresh_key(refresh_token))
            cache.set(_spent_refresh_key(refresh_token), entry, REFRESH_TTL)
            _publish_on_an_earlier_release(entry, successor)
            raise ConnectionError("cache unavailable")

        with monkeypatch.context() as patched:
            patched.setattr(
                oauth_provider, "_commit_token_exchange", publish_next_to_an_old_pod
            )
            failed = await app.renew(refresh_token)

        assert failed.status_code >= 500
        assert len(published_here) == (fails == "after-publishing")
        assert not _renews_on_an_earlier_release(refresh_token)
        assert _renews_on_an_earlier_release(successor)
        assert (await app.renew(successor)).status_code == 200
        _assert_refused(await app.renew(refresh_token))

    async def test_entry_stays_away_when_only_the_reply_to_the_commit_is_lost(
        self, app, monkeypatch, pair
    ):
        """The rows were committed, so the token is used and its successor is valid."""
        from mcp_server import provider_refresh_grants

        refresh_token = pair["refresh_token"]
        rotate = provider_refresh_grants.rotate
        publish = oauth_provider._commit_token_exchange
        published = []

        def publish_and_note(**kwargs):
            publish(**kwargs)
            published.append(kwargs["refresh"].token)

        def rotate_without_a_reply(**kwargs):
            rotate(**kwargs)
            raise OperationalError("server closed the connection unexpectedly")

        with monkeypatch.context() as patched:
            patched.setattr(oauth_provider, "_commit_token_exchange", publish_and_note)
            patched.setattr(provider_refresh_grants, "rotate", rotate_without_a_reply)
            failed = await app.renew(refresh_token)

        assert failed.status_code >= 500
        assert (await _row(refresh_token)).used_at is not None
        assert cache.get(_refresh_key(refresh_token)) is None
        [successor] = published
        assert (await app.renew(successor)).status_code == 200

    @pytest.mark.parametrize("lookup", ["fails", "finds-an-unused-row"])
    async def test_entry_stays_away_unless_the_rows_do_not_hold_the_token(
        self, app, monkeypatch, user, workspace, pair, lookup
    ):
        """A first renewal fails after it consumed the entry. The entry is put back only
        if the rows can be read and hold no row of the token, not even an unused one."""
        from mcp_server import provider_refresh_grants

        refresh_token = pair["refresh_token"]
        connection_row = await _connection(user, workspace)
        family_id = provider_refresh_grants.family_id_for(pair["grant_id"])
        find = provider_refresh_grants.find
        renewal_failed = threading.Event()
        found = []

        def fail_after_publishing():
            renewal_failed.set()
            raise ConnectionError("cache unavailable")

        def record_unused():
            """What another request writes after the rows of this one rolled back."""
            family = MCPOAuthRefreshFamily.objects.create(
                id=family_id,
                connection=connection_row,
                client_id=app.client_id,
                scope=provider_refresh_grants.scope_to_store(
                    SCOPES, family_id=family_id, grant_id=pair["grant_id"]
                ),
            )
            MCPOAuthRefreshToken.objects.create(
                family=family,
                token_hash=hash_refresh_token(refresh_token),
                expires_at=timezone.now() + timedelta(hours=1),
            )

        def find_after_the_failure(*, token_hash):
            if not renewal_failed.is_set():
                return find(token_hash=token_hash)
            if lookup == "fails":
                found.append(None)
                raise OperationalError("server closed the connection unexpectedly")
            record_unused()
            found.append(find(token_hash=token_hash))
            return found[-1]

        with monkeypatch.context() as patched:
            patched.setattr(provider_refresh_grants, "find", find_after_the_failure)
            with _after_publishing(monkeypatch, fail_after_publishing):
                failed = await app.renew(refresh_token)

        assert failed.status_code >= 500
        assert len(found) == 1, "the rows were not looked up once after the failure"
        assert cache.get(_refresh_key(refresh_token)) is None
        if lookup == "fails":
            _assert_refused(await app.renew(refresh_token))
        else:
            assert found[0] is not None
            assert not found[0].used
            # The row holds the token, so a retry does not need the entry.
            assert (await app.renew(refresh_token)).status_code == 200

    @pytest.mark.parametrize("record", ["new", "old", "evicted"])
    async def test_token_an_old_pod_renewed_ends_the_grant_when_sent_again(
        self, app, user, workspace, record
    ):
        """An old pod leaves the row of the token unused. The new pair in the index
        shows that its renewal went through, also without the spent record."""
        issued = await app.authorize(user, workspace)
        refresh_token = issued["refresh_token"]
        successor = _mint_on_an_earlier_release(app.client_id, user)
        minutes_ago = 0 if record == "new" else 2
        _renew_on_an_earlier_release(refresh_token, successor, minutes_ago=minutes_ago)
        if record == "evicted":
            _evict(_spent_refresh_key(refresh_token))
        assert (await _row(refresh_token)).used_at is None
        assert _renews_on_an_earlier_release(successor)

        _assert_refused(await app.renew(refresh_token))

        family = (await _row(refresh_token)).family
        assert family.revoked_reason == "refresh_token_reuse"
        assert not _renews_on_an_earlier_release(successor)
        _assert_refused(await app.renew(successor))
        assert not await _signs_in(issued["access_token"])

    async def test_pairs_from_before_the_grant_was_recorded_do_not_count(
        self, app, user, pair
    ):
        older = _mint_on_an_earlier_release(app.client_id, user)
        _renew_on_an_earlier_release(pair["refresh_token"], older)
        recorded = await app.renew(older)
        assert recorded.status_code == 200, recorded.text
        refresh_token = recorded.json()["refresh_token"]
        _try_on_an_earlier_release(refresh_token, minutes_ago=2)
        _evict(_refresh_key(refresh_token))

        assert (await app.renew(refresh_token)).status_code == 200

    @pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "cache-only"])
    async def test_failed_commit_after_a_failed_try_on_an_old_pod(
        self, app, monkeypatch, user, workspace, pair, recorded
    ):
        """The pair that was published before the commit failed is in the index too.
        It is not one of an old pod, so the token is still unused."""
        if recorded:
            refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        else:
            refresh_token = pair["refresh_token"]
        _try_on_an_earlier_release(refresh_token, minutes_ago=2)

        with _after_publishing(monkeypatch, _fail_the_commit):
            failed = await app.renew(refresh_token)

        assert failed.status_code >= 500
        assert (await app.renew(refresh_token)).status_code == 200

    async def test_without_the_index_the_rows_decide(self, app, user, workspace):
        """With the index gone too, nothing shows that an old pod renewed the token,
        and it renews once more here. The rows learn of the other pair when that one
        is renewed here. From then on, using this one ends the grant."""
        refresh_token = (await app.authorize(user, workspace))["refresh_token"]
        successor = _mint_on_an_earlier_release(app.client_id, user)
        _renew_on_an_earlier_release(refresh_token, successor, minutes_ago=2)
        _evict(f"{USER_GRANTS_INDEX_PREFIX}{user.id}")

        renewed = await app.renew(refresh_token)
        assert renewed.status_code == 200, renewed.text
        assert (await app.renew(successor)).status_code == 200

        _assert_refused(await app.renew(renewed.json()["refresh_token"]))
        family = (await _row(refresh_token)).family
        assert family.revoked_reason == "refresh_token_reuse"

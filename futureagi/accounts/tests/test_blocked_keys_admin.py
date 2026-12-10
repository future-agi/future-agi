import fnmatch
import uuid

import pytest
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache, caches
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.test import RequestFactory

from accounts.admin import BlockedKeyProxy
from accounts.models.user import User
from accounts.services import auth_security_rate as admission
from accounts.views.user import CustomTokenObtainPairView
from tfc.utils.client_ip import get_auth_peer

CHANGELIST_URL = "/admin/accounts/blockedkeyproxy/"
DELETE_URL = "/admin/accounts/blockedkeyproxy/delete/"
SIGN_IN_PEER = "203.0.113.40"


class _FakeRedis:
    """Records deletes; SCAN returns every stored key matching the pattern."""

    def __init__(self, keys):
        self.keys = list(keys)
        self.scanned = False
        self.deleted = []

    def scan(self, cursor, match="*", count=None):
        self.scanned = True
        matches = [key for key in self.keys if fnmatch.fnmatchcase(key, match)]
        return 0, [key.encode() for key in matches]

    def ttl(self, key):
        return 60

    def delete(self, key):
        self.deleted.append(key)


class _LocalStoreRedis:
    """SCAN, TTL and DEL over the test's local cache. Each key is named as Redis
    names it: the cache's own key, with its prefix and version."""

    def __init__(self):
        self.store = caches["default"]
        self.base = str(self.store.make_key(""))

    def held(self):
        # The local cache keeps each entry under that same name.
        return {
            raw
            for raw in list(self.store._cache)
            if self.store.has_key(raw[len(self.base) :])
        }

    def scan(self, cursor, match="*", count=None):
        found = [raw for raw in self.held() if fnmatch.fnmatchcase(raw, match)]
        return 0, [raw.encode() for raw in found]

    def ttl(self, key):
        return 60

    def delete(self, key):
        self.store.delete(key[len(self.base) :])


@pytest.fixture
def blocked_keys_admin():
    return admin.site._registry[BlockedKeyProxy]


@pytest.fixture
def listed_key():
    return str(cache.make_key("blocked_ip_203.0.113.7"))


@pytest.fixture
def lookalike_key():
    return str(cache.make_key("x:blocked_ip_198.51.100.9"))


@pytest.fixture
def unprefixed_key():
    return "other:blocked_ip_192.0.2.5"


@pytest.fixture
def fake_redis(monkeypatch, listed_key, lookalike_key, unprefixed_key):
    fake = _FakeRedis([listed_key, lookalike_key, unprefixed_key])
    monkeypatch.setattr("django_redis.get_redis_connection", lambda alias: fake)
    return fake


def _make_user(organization, label, **flags):
    return User.objects.create(
        email=f"{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        name=label.title(),
        organization=organization,
        is_active=True,
        **flags,
    )


@pytest.fixture
def staff_user(db, organization):
    return _make_user(organization, "operator", is_staff=True, is_superuser=False)


@pytest.fixture
def superuser(db, organization):
    return _make_user(organization, "root", is_staff=True, is_superuser=True)


def _request(rf_method, url, user, data=None):
    request = rf_method(url, data) if data is not None else rf_method(url)
    request.user = user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


@pytest.mark.django_db
class TestBlockedKeysAdminAccess:
    def test_non_superuser_staff_cannot_open_the_list(
        self, blocked_keys_admin, staff_user, fake_redis
    ):
        request = _request(RequestFactory().get, CHANGELIST_URL, staff_user)

        with pytest.raises(PermissionDenied):
            blocked_keys_admin.blocked_keys_view(request)
        assert fake_redis.scanned is False

    def test_model_view_permission_does_not_open_the_list(
        self, blocked_keys_admin, staff_user, fake_redis
    ):
        content_type = ContentType.objects.get_for_model(
            BlockedKeyProxy, for_concrete_model=False
        )
        permission, _ = Permission.objects.get_or_create(
            codename="view_blockedkeyproxy",
            content_type=content_type,
            defaults={"name": "Can view Blocked Key"},
        )
        staff_user.user_permissions.add(permission)
        operator = User.objects.get(pk=staff_user.pk)  # drop the perm cache
        request = _request(RequestFactory().get, CHANGELIST_URL, operator)

        assert operator.has_perm("accounts.view_blockedkeyproxy")
        assert blocked_keys_admin.has_view_permission(request) is False
        with pytest.raises(PermissionDenied):
            blocked_keys_admin.blocked_keys_view(request)
        assert fake_redis.scanned is False

    def test_non_superuser_staff_cannot_delete_keys(
        self, blocked_keys_admin, staff_user, fake_redis, listed_key
    ):
        request = _request(
            RequestFactory().post, DELETE_URL, staff_user, {"key": listed_key}
        )

        with pytest.raises(PermissionDenied):
            blocked_keys_admin.delete_key_view(request)
        assert fake_redis.deleted == []


@pytest.mark.django_db
class TestBlockedKeysAdminKeys:
    def test_list_shows_only_keys_the_delete_action_accepts(
        self, blocked_keys_admin, superuser, fake_redis, listed_key
    ):
        request = _request(RequestFactory().get, CHANGELIST_URL, superuser)

        response = blocked_keys_admin.blocked_keys_view(request)

        assert response.status_code == 200
        content = str(response.context_data["content"])
        assert listed_key in content
        assert "198.51.100.9" not in content
        assert "192.0.2.5" not in content

    def test_delete_accepts_only_exact_cache_keys(
        self,
        blocked_keys_admin,
        superuser,
        fake_redis,
        listed_key,
        lookalike_key,
        unprefixed_key,
    ):
        rf = RequestFactory()

        for key in (lookalike_key, unprefixed_key):
            response = blocked_keys_admin.delete_key_view(
                _request(rf.post, DELETE_URL, superuser, {"key": key})
            )
            assert response.status_code == 400
        assert fake_redis.deleted == []

        response = blocked_keys_admin.delete_key_view(
            _request(rf.post, DELETE_URL, superuser, {"key": listed_key})
        )

        assert response.status_code == 302
        assert response["Location"] == "../"
        assert fake_redis.deleted == [listed_key]


@pytest.fixture
def sign_in_store(settings, monkeypatch):
    """A local cache of its own, read by the blocked keys list as its Redis.
    One failed sign-in reaches the address and email limit and the account
    limit, and admission keeps one slot per address and email."""
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": uuid.uuid4().hex,
        }
    }
    settings.TESTING = True
    settings.AUTH_SECURITY_RATE_LIMIT_ENABLED = True
    settings.AUTH_TRUSTED_PROXY_CIDRS = "198.51.100.0/24"
    settings.MAX_LOGIN_ATTEMPTS = 1
    settings.MAX_LOGIN_ATTEMPTS_PER_ACCOUNT = 1
    store = _LocalStoreRedis()
    monkeypatch.setattr("django_redis.get_redis_connection", lambda alias: store)
    return store


def _sign_in_post(email):
    return RequestFactory().post(
        "/accounts/token/",
        data={"email": email},
        content_type="application/json",
        REMOTE_ADDR=SIGN_IN_PEER,
    )


@pytest.mark.django_db
class TestSignInBlocksInTheList:
    def test_a_sign_in_block_is_listed_and_cleared(
        self, blocked_keys_admin, superuser, sign_in_store
    ):
        email = f"blocked-{uuid.uuid4().hex[:8]}@example.test"
        before = sign_in_store.held()
        # A failed sign-in: admission keeps its slot, and the failure writes
        # the address and email count and block and the account count and
        # block. The address is then refused at admission.
        refused = HttpResponse(status=400)
        request = _sign_in_post(email)
        assert admission.admit(request, "signin", lambda r: refused) is refused
        peer = get_auth_peer(request)
        failed = CustomTokenObtainPairView()._failed_credentials(
            email, peer, admission.reserve_account_attempt(email)
        )
        assert failed.data["result"]["error_code"] == "LOGIN_TOO_MANY_ATTEMPTS"
        retry = admission.admit(_sign_in_post(email), "signin", lambda r: refused)
        assert retry.status_code == 429

        written = sign_in_store.held() - before
        attempts_key, block_key = admission.login_attempt_keys(email, peer)
        account_key, account_block_key = admission.account_attempt_keys(email)
        named = {attempts_key, block_key, account_key, account_block_key}
        assert {str(cache.make_key(key)) for key in named} <= written
        assert sum(":auth-admission:" in raw for raw in written) == 2

        rf = RequestFactory()
        listed = blocked_keys_admin.blocked_keys_view(
            _request(rf.get, CHANGELIST_URL, superuser)
        )

        content = str(listed.context_data["content"])
        for raw in written:
            assert f'name="key" value="{raw}"' in content
        for label in (
            "Blocked Sign-in (Address + Email)",
            "Failed Sign-ins (Address + Email)",
            "Blocked Account (All Addresses)",
            "Account Sign-in Attempts (All Addresses)",
            "Account Route Admission Window",
        ):
            assert label in content
        # Each key carries its own label, never the one of the older keys.
        assert "Failed Login Attempts" not in content
        # A digest shows as a short label; the whole key is in the form only.
        shown = (("address + email", block_key), ("email", account_block_key))
        for name, key in shown:
            digest = key.split(":", 1)[1]
            assert f"<strong>{name}: digest {digest[:12]}...</strong>" in content
            assert f"<strong>{digest}</strong>" not in content
        assert content.count("<strong>address: digest ") == 2

        for raw in written:
            cleared = blocked_keys_admin.delete_key_view(
                _request(rf.post, DELETE_URL, superuser, {"key": raw})
            )
            assert cleared.status_code == 302
        assert not written & sign_in_store.held()
        assert cache.get(block_key) is None
        assert cache.get(account_block_key) is None
        relisted = blocked_keys_admin.blocked_keys_view(
            _request(rf.get, CHANGELIST_URL, superuser)
        )
        relisted_content = str(relisted.context_data["content"])
        assert not any(raw in relisted_content for raw in written)
        # The address is let in to sign in to the account again.
        allowed = HttpResponse(status=200)
        again = admission.admit(_sign_in_post(email), "signin", lambda r: allowed)
        assert again is allowed

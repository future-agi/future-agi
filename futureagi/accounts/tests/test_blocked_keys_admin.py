import fnmatch
import uuid

import pytest
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory

from accounts.admin import BlockedKeyProxy
from accounts.models.user import User

CHANGELIST_URL = "/admin/accounts/blockedkeyproxy/"
DELETE_URL = "/admin/accounts/blockedkeyproxy/delete/"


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

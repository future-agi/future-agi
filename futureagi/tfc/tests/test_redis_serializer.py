"""Unit tests for SignedSafeCacheSerializer (JSON-first HMAC Redis cache serializer)."""

from __future__ import annotations

import pickle
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from django_redis import get_redis_connection
from django_redis.serializers.pickle import PickleSerializer

from tfc.utils.redis_serializer import SignedSafeCacheSerializer


@pytest.mark.unit
class TestSignedSafeCacheSerializer:
    def test_json_fastpath_roundtrip(self):
        ser = SignedSafeCacheSerializer({})
        value = {"k": [1, True, 3.5, "ok", None]}

        raw = ser.dumps(value)

        assert raw.startswith(b"v2:json:")
        assert ser.loads(raw) == value

    def test_non_json_objects_roundtrip_under_hmac(self):
        ser = SignedSafeCacheSerializer({})
        uid = uuid4()
        now = datetime(2026, 12, 10, 6, 40, tzinfo=UTC)
        obj = {"id": uid, "ts": now, "amt": Decimal("12.34"), "tags": ("a", "b")}

        raw = ser.dumps(obj)

        assert raw.startswith(b"v2:hmac:")
        assert ser.loads(raw) == obj

    def test_forged_unsigned_pickle_rejected_without_reduce(self):
        ser = SignedSafeCacheSerializer({})
        executed: list[str] = []

        class _Exploit:
            def __reduce__(self):
                return (executed.append, ("pwned",))

        forged = pickle.dumps(_Exploit())

        assert ser.loads(forged) is None
        assert executed == []

    def test_tampered_hmac_tag_rejected_without_reduce(self):
        ser = SignedSafeCacheSerializer({})
        executed: list[str] = []

        class _Exploit:
            def __reduce__(self):
                return (executed.append, ("pwned",))

        forged = pickle.dumps(_Exploit())
        tampered = b"v2:hmac:" + (b"0" * 64) + b":" + forged

        assert ser.loads(tampered) is None
        assert executed == []

    def test_malformed_envelopes_and_non_bytes_return_none(self):
        ser = SignedSafeCacheSerializer({})

        assert ser.loads(None) is None  # type: ignore[arg-type]
        assert ser.loads("not-bytes") is None  # type: ignore[arg-type]
        assert ser.loads(b"v2:json:{bad-json") is None
        assert ser.loads(b"v2:hmac:short") is None
        assert ser.loads(b"v2:hmac:" + (b"a" * 64) + b"missing-colon") is None

    def test_settings_configures_signed_safe_cache_serializer(self):
        settings_path = Path(__file__).resolve().parents[1] / "settings" / "settings.py"
        content = settings_path.read_text(encoding="utf-8")
        assert (
            '"SERIALIZER": "tfc.utils.redis_serializer.SignedSafeCacheSerializer"'
            in content
        )


@pytest.mark.unit
class TestSessionEntriesDuringARollingUpdate:
    """Old pods run beside new ones and read the same cached sessions.

    v1.67.0 and older use django-redis' default ``PickleSerializer``: plain
    ``pickle.loads()`` on every value.
    """

    @staticmethod
    def _session(token: str = "token_digest") -> dict:
        # The cached user is a Django object, so the entry is never pure JSON.
        return {token: "0" * 64, "user": SimpleNamespace(pk=uuid4())}

    @pytest.mark.parametrize("token", ["token_digest", "token"])
    def test_session_entry_carries_the_prefix_and_roundtrips(self, token):
        ser = SignedSafeCacheSerializer({})
        session = self._session(token)

        raw = ser.dumps(session)

        assert raw.startswith(b"N.v2:hmac:")
        assert ser.loads(raw) == session

    def test_unsigned_reader_sees_a_session_as_a_cache_miss(self):
        raw = SignedSafeCacheSerializer({}).dumps(self._session())

        assert pickle.loads(raw) is None
        assert PickleSerializer({}).loads(raw) is None

    def test_session_entry_without_the_prefix_is_still_read(self):
        # Written by a v1.68.0 pod.
        ser = SignedSafeCacheSerializer({})
        session = self._session()

        raw = ser.dumps(session).removeprefix(b"N.")

        assert raw.startswith(b"v2:hmac:")
        assert ser.loads(raw) == session

    def test_changed_signature_behind_the_prefix_is_refused(self):
        ser = SignedSafeCacheSerializer({})
        executed: list[str] = []

        class _Exploit:
            def __reduce__(self):
                return (executed.append, ("pwned",))

        forged = b"N.v2:hmac:" + (b"0" * 64) + b":" + pickle.dumps(_Exploit())
        raw = ser.dumps(self._session())
        changed = raw[:-1] + bytes([raw[-1] ^ 1])

        assert ser.loads(forged) is None
        assert ser.loads(changed) is None
        assert executed == []

    def test_unsigned_value_behind_the_prefix_is_refused(self):
        ser = SignedSafeCacheSerializer({})
        executed: list[str] = []

        class _Exploit:
            def __reduce__(self):
                return (executed.append, ("pwned",))

        assert ser.loads(b"N." + pickle.dumps(_Exploit())) is None
        assert ser.loads(b"N.N." + pickle.dumps(_Exploit())) is None
        assert ser.loads(b"N.") is None
        assert executed == []

    @pytest.mark.parametrize(
        "value",
        [
            None,
            True,
            "text",
            {"k": [1, 2.5, None]},
            {"token": "mcp-token", "client_id": "c"},
            {"token": "t", "user": "plain text"},
            {"token_digest": "d", "at": datetime(2026, 12, 26, tzinfo=UTC)},
            {"user": UUID(int=1)},
            {"token": "t", "at": datetime(2026, 12, 26, tzinfo=UTC)},
            [{"token": "t", "user": UUID(int=1)}],
            (1, 2),
        ],
    )
    def test_every_other_value_has_no_prefix(self, value):
        ser = SignedSafeCacheSerializer({})

        raw = ser.dumps(value)

        assert raw.startswith((b"v2:json:", b"v2:hmac:"))
        assert ser.loads(raw) == value


@pytest.mark.integration
@pytest.mark.django_db
def test_a_real_sign_in_is_no_cached_entry_for_an_old_pod(
    api_client, user, django_capture_on_commit_callbacks, settings
):
    """What a sign-in and a request leave in Redis, as v1.67.0 reads it."""
    settings.CACHES = {
        **settings.CACHES,
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": settings.REDIS_URL,
            "KEY_PREFIX": f"old-pods-{uuid4().hex}",
            "TIMEOUT": 60,
            "OPTIONS": {
                "SERIALIZER": "tfc.utils.redis_serializer.SignedSafeCacheSerializer",
            },
        },
    }
    redis = get_redis_connection("default")
    pattern = f"{settings.CACHES['default']['KEY_PREFIX']}:*access_token_*"

    def sessions():
        return [redis.get(key) for key in redis.scan_iter(match=pattern)]

    def signed_in():
        with django_capture_on_commit_callbacks(execute=True):
            answer = api_client.post(
                "/accounts/token/",
                {"email": user.email, "password": "testpassword123"},
                format="json",
            )
        return answer.json()["access"]

    try:
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {signed_in()}")
        [after_the_sign_in] = sessions()
        redis.delete(*redis.scan_iter(match=pattern))
        with django_capture_on_commit_callbacks(execute=True):
            assert api_client.get("/accounts/user-info/").status_code == 200
        [after_a_request] = sessions()

        for raw in (after_the_sign_in, after_a_request):
            assert raw.startswith(b"N.v2:hmac:")
            assert PickleSerializer({}).loads(raw) is None
            assert SignedSafeCacheSerializer({}).loads(raw)["user"].pk == user.pk
        # and the session goes on from the cache
        assert api_client.get("/accounts/user-info/").status_code == 200
    finally:
        for key in redis.scan_iter(
            match=f"{settings.CACHES['default']['KEY_PREFIX']}:*"
        ):
            redis.delete(key)

"""Unit tests for SignedSafeCacheSerializer (JSON-first HMAC Redis cache serializer)."""

from __future__ import annotations

import pickle
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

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
        settings_path = (
            Path(__file__).resolve().parents[1] / "settings" / "settings.py"
        )
        content = settings_path.read_text(encoding="utf-8")
        assert (
            '"SERIALIZER": "tfc.utils.redis_serializer.SignedSafeCacheSerializer"'
            in content
        )

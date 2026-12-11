"""Unit tests for gateway API key effective expiry status serialization."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from django.utils import timezone

from agentcc.serializers.api_key import AgentccAPIKeySerializer


def test_serializer_marks_past_expires_at_active_key_as_expired():
    serializer = AgentccAPIKeySerializer()
    expired_key = SimpleNamespace(
        status="active",
        expires_at=timezone.now() - timedelta(minutes=5),
    )
    assert serializer.get_status(expired_key) == "expired"


def test_serializer_keeps_future_and_non_expiring_active_keys_active():
    serializer = AgentccAPIKeySerializer()
    future_key = SimpleNamespace(
        status="active",
        expires_at=timezone.now() + timedelta(hours=1),
    )
    no_expiry_key = SimpleNamespace(status="active", expires_at=None)
    assert serializer.get_status(future_key) == "active"
    assert serializer.get_status(no_expiry_key) == "active"


def test_serializer_preserves_revoked_status_even_if_expired():
    serializer = AgentccAPIKeySerializer()
    revoked_key = SimpleNamespace(
        status="revoked",
        expires_at=timezone.now() - timedelta(days=1),
    )
    assert serializer.get_status(revoked_key) == "revoked"

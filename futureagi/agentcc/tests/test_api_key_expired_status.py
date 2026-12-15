"""Unit tests for gateway API key effective expiry status serialization."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.utils import timezone
from rest_framework import serializers

from agentcc.serializers.api_key import AgentccAPIKeySerializer


def _serialize_status(status: str, expires_at) -> str:
    serializer = AgentccAPIKeySerializer()
    instance = SimpleNamespace(status=status, expires_at=expires_at, metadata={})
    with mock.patch.object(
        serializers.ModelSerializer,
        "to_representation",
        return_value={"status": status, "expires_at": expires_at},
    ):
        return serializer.to_representation(instance)["status"]


def test_serializer_marks_past_expires_at_active_key_as_expired():
    assert _serialize_status("active", timezone.now() - timedelta(minutes=5)) == (
        "expired"
    )


def test_serializer_keeps_future_and_non_expiring_active_keys_active():
    assert _serialize_status("active", timezone.now() + timedelta(hours=1)) == "active"
    assert _serialize_status("active", None) == "active"


def test_serializer_preserves_revoked_status_even_if_expired():
    assert _serialize_status("revoked", timezone.now() - timedelta(days=1)) == "revoked"

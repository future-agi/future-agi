"""Regression tests for OME-1524: effective expired key status and stable created_at."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from agentcc.contracts.gateway_admin import SyncedKey
from agentcc.models import AgentccAPIKey
from agentcc.serializers.api_key import AgentccAPIKeySerializer
from agentcc.services.auth_bridge import gateway_key_payload


@pytest.mark.unit
def test_api_key_serializer_reports_expired_when_expires_at_passed():
    now = timezone.now()
    expired_key = AgentccAPIKey(
        name="expired-demo",
        owner="alice@example.com",
        gateway_key_id="key_expired_1",
        key_prefix="sk-agentcc-exp1...",
        status=AgentccAPIKey.ACTIVE,
        expires_at=now - timedelta(minutes=5),
    )
    active_key = AgentccAPIKey(
        name="active-demo",
        owner="alice@example.com",
        gateway_key_id="key_active_1",
        key_prefix="sk-agentcc-act1...",
        status=AgentccAPIKey.ACTIVE,
        expires_at=now + timedelta(hours=1),
    )

    expired_data = AgentccAPIKeySerializer(expired_key).data
    active_data = AgentccAPIKeySerializer(active_key).data

    assert expired_data["status"] == "expired"
    assert active_data["status"] == "active"


@pytest.mark.unit
def test_gateway_key_payload_includes_original_created_at_matching_contract():
    original_created = datetime(2025, 2, 14, 8, 30, 0, 123456, tzinfo=UTC)
    expires = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
    key = SimpleNamespace(
        gateway_key_id="key_ome1524_sync",
        name="stable-created-at",
        owner="alice@example.com",
        key_hash="a" * 64,
        key_prefix="sk-agentcc-abcd...",
        allowed_models=["openrouter/openai/gpt-4o-mini"],
        allowed_providers=["openrouter"],
        metadata={},
        metadata_enforcement="off",
        organization_id="00000000-0000-0000-0000-000000000001",
        user_id="00000000-0000-0000-0000-000000000002",
        created_at=original_created,
        expires_at=expires,
    )

    payload_1 = gateway_key_payload(key)
    payload_2 = gateway_key_payload(key)

    assert payload_1["created_at"] == original_created.isoformat()
    assert payload_2["created_at"] == original_created.isoformat()

    parsed = SyncedKey.model_validate(payload_1)
    assert parsed.created_at == original_created.isoformat()
    assert parsed.expires_at == expires.isoformat()

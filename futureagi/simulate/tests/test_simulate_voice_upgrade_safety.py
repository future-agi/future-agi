"""Upgrade-safety tests for legacy Twilio payloads and call metadata key scrubbing."""

from __future__ import annotations

from simulate.services.call_evidence import _KNOWN_PROVIDERS
from simulate.services.call_provider import (
    _PAYLOAD_PROVIDER_ORDER,
    _payload_provider,
)
from tracer.models.observability_provider import ProviderChoices


def test_twilio_listed_in_known_provider_lists():
    assert ProviderChoices.TWILIO.value in _PAYLOAD_PROVIDER_ORDER
    assert ProviderChoices.TWILIO in _KNOWN_PROVIDERS


def test_payload_provider_reads_legacy_refiled_twilio_shape():
    legacy_inbound = {
        "livekit": {
            "twilio": {
                "sid": "CA0000",
                "status": "completed",
                "recording": {"combined": "https://cdn.example.com/a.wav"},
            }
        }
    }
    legacy_empty = {"livekit": {"twilio": {}}}
    mixed_reingested = {
        "livekit": {"twilio": {"sid": "CA0000"}},
        "twilio": {"sid": "CA0000"},
    }
    genuine_livekit = {"livekit": {"room_name": "room-1", "egress_id": "eg-1"}}

    assert _payload_provider(legacy_inbound) == ProviderChoices.TWILIO.value
    assert _payload_provider(legacy_empty) == ProviderChoices.TWILIO.value
    assert _payload_provider(mixed_reingested) == ProviderChoices.TWILIO.value
    assert _payload_provider(genuine_livekit) == ProviderChoices.LIVEKIT.value
    assert (
        _payload_provider({"twilio": {"sid": "CA1111"}})
        == ProviderChoices.TWILIO.value
    )

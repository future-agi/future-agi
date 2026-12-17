"""Upgrade-safety tests for legacy Twilio payloads and call metadata key scrubbing."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.db.models import Value

from simulate.management.commands.scrub_call_metadata_keys import (
    scrub_legacy_user_api_keys,
)
from simulate.models.run_test import CreateCallExecution
from simulate.models.test_execution import CallExecution
from simulate.services.call_evidence import _KNOWN_PROVIDERS
from simulate.services.call_provider import (
    _PAYLOAD_PROVIDER_ORDER,
    _payload_provider,
    _resolved_provider,
)
from simulate.tests.test_call_recording_read_paths import _voice_run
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
    legacy_empty: dict[str, dict[str, dict[str, object]]] = {"livekit": {"twilio": {}}}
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
        _payload_provider({"twilio": {"sid": "CA1111"}}) == ProviderChoices.TWILIO.value
    )


@pytest.mark.django_db
def test_sql_resolved_provider_handles_mixed_legacy_and_new_twilio_shapes(
    organization, workspace
):
    run_test, _test_exec, calls = _voice_run(organization, workspace, calls=3)
    # Clear agent_definition.provider so resolution exercises the SQL Case over provider_call_data.
    run_test.agent_definition.provider = ""
    run_test.agent_definition.save(update_fields=["provider"])

    legacy_call, modern_call, genuine_livekit_call = calls
    CallExecution.no_workspace_objects.filter(pk=legacy_call.pk).update(
        provider_call_data={
            "livekit": {"twilio": {"sid": "CA_LEGACY_1", "status": "completed"}}
        }
    )
    CallExecution.no_workspace_objects.filter(pk=modern_call.pk).update(
        provider_call_data={"twilio": {"sid": "CA_NEW_2", "status": "completed"}}
    )
    CallExecution.no_workspace_objects.filter(pk=genuine_livekit_call.pk).update(
        provider_call_data={"livekit": {"room_name": "rm-1", "egress_id": "eg-1"}}
    )

    resolved = dict(
        CallExecution.no_workspace_objects.filter(
            id__in=[legacy_call.id, modern_call.id, genuine_livekit_call.id]
        )
        .annotate(effective_provider=_resolved_provider(Value("")))
        .values_list("id", "effective_provider")
    )
    assert resolved[legacy_call.id] == ProviderChoices.TWILIO.value
    assert resolved[modern_call.id] == ProviderChoices.TWILIO.value
    assert resolved[genuine_livekit_call.id] == ProviderChoices.LIVEKIT.value

    # Run-level distinct providers across legacy + modern Twilio calls stay single-valued.
    twilio_providers = set(
        CallExecution.no_workspace_objects.filter(
            id__in=[legacy_call.id, modern_call.id]
        )
        .annotate(effective_provider=_resolved_provider(Value("")))
        .values_list("effective_provider", flat=True)
    )
    assert twilio_providers == {ProviderChoices.TWILIO.value}


@pytest.mark.django_db
def test_scrub_legacy_user_api_keys_keyset_idempotent_and_non_forwarding(
    organization, workspace
):
    _run_test, _test_exec, calls = _voice_run(organization, workspace, calls=3)
    queues = []
    for idx, call in enumerate(calls):
        CallExecution.no_workspace_objects.filter(pk=call.pk).update(
            call_metadata={
                "call_direction": "outbound",
                "user_api_key": f"legacy-key-{idx}",
                "keep_me": f"v-{idx}",
            }
        )
        queues.append(
            CreateCallExecution.objects.create(
                call_execution=call,
                phone_number_id="",
                to_number="+15550000000",
                system_prompt="test prompt",
                voice_settings={},
                metadata={
                    "call_direction": "outbound",
                    "user_api_key": f"legacy-q-key-{idx}",
                    "scenario_name": "Outbound Scenario",
                },
            )
        )

    # Small batch_size exercises multi-page keyset pagination.
    first = scrub_legacy_user_api_keys(batch_size=2)
    assert first["create_call_execution"] >= 3
    assert first["call_execution"] >= 3

    for idx, call in enumerate(calls):
        call.refresh_from_db()
        assert "user_api_key" not in call.call_metadata
        assert call.call_metadata["keep_me"] == f"v-{idx}"
    for q in queues:
        q.refresh_from_db()
        assert "user_api_key" not in q.metadata
        assert q.metadata["scenario_name"] == "Outbound Scenario"

    # Second run is a clean idempotent no-op.
    second = scrub_legacy_user_api_keys(batch_size=2)
    assert second == {"create_call_execution": 0, "call_execution": 0}

    # Static regression check: rerun and outbound queue builders no longer write user_api_key.
    sim_root = Path(__file__).resolve().parents[1]
    assert '"user_api_key":' not in (sim_root / "views" / "run_test.py").read_text()
    assert (
        'metadata["user_api_key"]'
        not in (sim_root / "services" / "test_executor.py").read_text()
    )

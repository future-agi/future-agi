from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from django.db import connections
from django.test import RequestFactory, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.user import Organization, User
from simulate.models import CallExecution, RunTest, Scenarios, TestExecution
from simulate.repositories.call_execution import CallExecutionRepository
from simulate.services.alk_simulate_ingestion import ingest_alk_sim_result
from simulate.services.voice_call_tokens import mint_call_token
from simulate.views.livekit_api import (
    CallExecutionUpdateView,
    LiveCallListenerTokenView,
    _handle_room_finished,
)
from tracer.models.observability_provider import ProviderChoices


def _make_voice_call_execution(organization, *, workflow_id="wf-initial", status=None):
    run_test = RunTest.no_workspace_objects.create(
        name=f"voice-lifecycle-{uuid4().hex[:8]}",
        organization=organization,
    )
    test_execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=f"scenario-{uuid4().hex[:8]}",
        organization=organization,
        scenario_type=Scenarios.ScenarioTypes.DATASET,
    )
    return CallExecution.no_workspace_objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=status or CallExecution.CallStatus.ONGOING,
        provider_call_data={
            ProviderChoices.LIVEKIT: {
                "workflow_id": workflow_id,
                "room_name": "",
            }
        },
    )


@pytest.mark.django_db(transaction=True)
def test_concurrent_set_once_patches_allow_only_one_winner(organization):
    """Two simultaneous call-token PATCHes racing to set different
    egress_id values on the same call serialize via select_for_update so
    strictly one succeeds (200) and the other is refused (403)."""
    call = _make_voice_call_execution(organization, workflow_id="wf-race-1")
    token_key = "concurrency-test-call-key"
    with override_settings(VOICE_CALL_TOKEN_KEY=token_key):
        token = mint_call_token(
            str(call.id), str(organization.id), 3600, workflow_id="wf-race-1"
        )
    barrier = threading.Barrier(2)
    statuses: list[int] = []
    lock = threading.Lock()

    def _worker(egress_id: str) -> None:
        try:
            factory = RequestFactory()
            request = factory.patch(
                f"/simulate/api/livekit/call-execution/{call.id}/",
                data=json.dumps(
                    {"provider_call_data": {"livekit": {"egress_id": egress_id}}}
                ),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            barrier.wait(timeout=5)
            resp = asyncio.run(
                CallExecutionUpdateView.as_view()(request, call_id=str(call.id))
            )
            with lock:
                statuses.append(resp.status_code)
        finally:
            connections.close_all()

    with (
        override_settings(VOICE_CALL_TOKEN_KEY=token_key),
        patch(
            "simulate.views.livekit_api._egress_room",
            new_callable=AsyncMock,
            return_value=f"call_{call.id}",
        ),
    ):
        t1 = threading.Thread(target=_worker, args=("EG_winner_a",))
        t2 = threading.Thread(target=_worker, args=("EG_winner_b",))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

    assert sorted(statuses) == [200, 403], f"expected [200, 403], got {statuses}"
    call.refresh_from_db()
    assert call.provider_call_data["livekit"]["egress_id"] in {
        "EG_winner_a",
        "EG_winner_b",
    }


@pytest.mark.django_db(transaction=True)
def test_concurrent_sip_room_binds_across_two_calls_allow_only_one_holder(
    organization,
):
    """Two simultaneous calls racing to bind the same SIP room serialize
    under a transaction-scoped advisory lock so only one call holds the room."""
    call_a = _make_voice_call_execution(organization, workflow_id="wf-bind-a")
    call_b = _make_voice_call_execution(organization, workflow_id="wf-bind-b")
    token_key = "concurrency-test-bind-key"
    sip_room = f"sip__+15550009999_{uuid4().hex[:6]}"

    with override_settings(VOICE_CALL_TOKEN_KEY=token_key):
        tok_a = mint_call_token(
            str(call_a.id), str(organization.id), 3600, workflow_id="wf-bind-a"
        )
        tok_b = mint_call_token(
            str(call_b.id), str(organization.id), 3600, workflow_id="wf-bind-b"
        )

    barrier = threading.Barrier(2)
    statuses: list[int] = []
    lock = threading.Lock()

    def _bind(call_obj, tok: str) -> None:
        try:
            factory = RequestFactory()
            request = factory.patch(
                f"/simulate/api/livekit/call-execution/{call_obj.id}/",
                data=json.dumps({"service_provider_call_id": sip_room}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {tok}",
            )
            barrier.wait(timeout=5)
            resp = asyncio.run(
                CallExecutionUpdateView.as_view()(request, call_id=str(call_obj.id))
            )
            with lock:
                statuses.append(resp.status_code)
        finally:
            connections.close_all()

    with (
        override_settings(VOICE_CALL_TOKEN_KEY=token_key),
        patch(
            "simulate.views.livekit_api._is_own_sip_room",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        t1 = threading.Thread(target=_bind, args=(call_a, tok_a))
        t2 = threading.Thread(target=_bind, args=(call_b, tok_b))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

    assert sorted(statuses) == [200, 403], f"expected [200, 403], got {statuses}"
    holders = CallExecution.no_workspace_objects.filter(
        service_provider_call_id=sip_room
    ).count()
    assert holders == 1


@pytest.mark.django_db(transaction=True)
def test_merge_provider_call_data_preserves_rerun_workflow_id_on_late_finish(
    organization,
):
    """A late first-run recording or call-data write merges only its own
    keys under a row lock and preserves a rerun's newer livekit.workflow_id."""
    call = _make_voice_call_execution(organization, workflow_id="wf-rerun-2")

    ok = asyncio.run(
        CallExecutionRepository.merge_provider_call_data(
            call.id,
            ProviderChoices.LIVEKIT,
            {
                "workflow_id": "wf-stale-1",
                "recording": {"combined": "https://s3.invalid/call.mp3"},
                "assistant_recording_url": "https://s3.invalid/assistant.mp3",
            },
        )
    )
    assert ok is True
    call.refresh_from_db()
    lk = call.provider_call_data[ProviderChoices.LIVEKIT]
    assert lk["workflow_id"] == "wf-rerun-2"
    assert lk["recording"] == {"combined": "https://s3.invalid/call.mp3"}
    assert lk["assistant_recording_url"] == "https://s3.invalid/assistant.mp3"


@pytest.mark.django_db
def test_listener_token_multi_org_returns_early_404(organization):
    """A user authenticated in Org B requesting Org A's ongoing call
    receives 404 from LiveCallListenerTokenView."""
    org_b = Organization.objects.create(name=f"Org-B-{uuid4().hex[:6]}")
    user = User.objects.create(
        email=f"multi-org-{uuid4().hex[:6]}@example.com",
        organization=organization,
    )
    call = _make_voice_call_execution(
        organization, status=CallExecution.CallStatus.ONGOING
    )

    factory = APIRequestFactory()
    request = factory.get(f"/simulate/api/livekit/listener-token/{call.id}/")
    force_authenticate(request, user=user)
    request.organization = org_b

    with patch("tfc.ee_gates.voice_sim_gate_response", return_value=None):
        response = LiveCallListenerTokenView.as_view()(request, call_id=str(call.id))

    assert response.status_code == 404


@pytest.mark.django_db
def test_alk_result_ingestion_preserves_bound_livekit_workflow_id(organization):
    """ALK result ingestion cannot overwrite an existing bound
    livekit.workflow_id or introduce a new workflow_id."""
    call = _make_voice_call_execution(organization, workflow_id="wf-bound-original")
    call.provider_call_data[ProviderChoices.LIVEKIT]["bridge_room_sid"] = "RM_bound"
    call.save(update_fields=["provider_call_data"])

    payload = {
        "status": "completed",
        "ended_reason": "call_completed",
        "duration_seconds": 30,
        "transcript": [],
        "provider_call_data": {
            "livekit": {
                "workflow_id": "wf-caller-supplied",
                "bridge_room_sid": "RM_caller_supplied",
                "room_name": f"call_{call.id}",
            }
        },
    }
    ingest_alk_sim_result(
        call_execution=call,
        organization=organization,
        payload=payload,
    )

    call.refresh_from_db()
    assert call.provider_call_data["livekit"]["workflow_id"] == "wf-bound-original"
    assert call.provider_call_data["livekit"]["bridge_room_sid"] == "RM_bound"


@pytest.mark.django_db
@pytest.mark.parametrize("keyed_by_provider", [True, False])
def test_alk_result_ingestion_cannot_mark_a_call_as_an_outbound_phone_call(
    organization, keyed_by_provider
):
    """Only the platform's phone dispatch writes livekit.outbound_sip, which
    result verification trusts; a result payload cannot introduce it."""
    call = _make_voice_call_execution(organization, workflow_id="wf-bound-original")
    livekit = {"outbound_sip": True, "room_name": "call_of_another_run"}

    ingest_alk_sim_result(
        call_execution=call,
        organization=organization,
        payload={
            "status": "completed",
            "ended_reason": "call_completed",
            "duration_seconds": 30,
            "transcript": [],
            "provider_call_data": (
                {"livekit": livekit} if keyed_by_provider else livekit
            ),
        },
    )

    call.refresh_from_db()
    assert call.provider_call_data["livekit"] == {
        "room_name": "call_of_another_run",
        "workflow_id": "wf-bound-original",
    }


@pytest.mark.django_db(transaction=True)
def test_room_finished_webhook_uses_trusted_room_timing_for_call_ended(organization):
    """_handle_room_finished computes call_ended duration from
    LiveKit's signed room.creation_time rather than caller-supplied duration_seconds."""
    call = _make_voice_call_execution(organization, workflow_id="wf-trusted-timing")
    call.duration_seconds = 9999
    call.save(update_fields=["duration_seconds"])

    created_at = datetime.now(tz=UTC) - timedelta(seconds=42)
    event = SimpleNamespace(
        room=SimpleNamespace(
            name=f"call_{call.id}",
            creation_time=int(created_at.timestamp()),
        )
    )

    with patch(
        "simulate.views.livekit_api._signal_temporal",
        new_callable=AsyncMock,
    ) as signal_mock:
        asyncio.run(_handle_room_finished(event))

    signal_mock.assert_awaited_once()
    _, signaled_wf, signaled_duration, _ = signal_mock.await_args.args
    assert signaled_wf == "wf-trusted-timing"
    assert 35 <= signaled_duration <= 60, (
        f"expected trusted room duration ~42s, got {signaled_duration}s"
    )


@pytest.mark.django_db(transaction=True)
def test_room_finished_webhook_retry_preserves_first_completion(organization):
    """Redelivered room_finished webhooks keep the first completion timestamps
    and duration without sending a duplicate Temporal signal."""
    call = _make_voice_call_execution(organization, workflow_id="wf-retry-guard")
    created_at = datetime.now(tz=UTC) - timedelta(seconds=30)
    event = SimpleNamespace(
        room=SimpleNamespace(
            name=f"call_{call.id}",
            sid="RM_retry_1",
            creation_time=int(created_at.timestamp()),
        )
    )

    with patch(
        "simulate.views.livekit_api._signal_temporal",
        new_callable=AsyncMock,
    ) as signal_mock:
        asyncio.run(_handle_room_finished(event))
        call.refresh_from_db()
        first_completed_at = call.completed_at
        first_ended_at = call.ended_at
        first_duration = call.duration_seconds
        first_started_at = call.started_at
        assert first_completed_at is not None
        assert first_ended_at is not None

        later = first_completed_at + timedelta(minutes=5)
        with patch("simulate.views.livekit_api.datetime") as mock_dt:
            mock_dt.now.return_value = later
            mock_dt.fromtimestamp.side_effect = datetime.fromtimestamp
            asyncio.run(_handle_room_finished(event))

        concurrent_updated = asyncio.run(
            CallExecutionRepository.update_lifecycle(
                call.id,
                completed_at=later,
                ended_at=later,
                duration_seconds=999,
                skip_if_room_finished=True,
                room_finished_sid="RM_retry_1",
            )
        )

    assert concurrent_updated is False
    signal_mock.assert_awaited_once()
    call.refresh_from_db()
    assert call.completed_at == first_completed_at
    assert call.ended_at == first_ended_at
    assert call.duration_seconds == first_duration
    assert call.started_at == first_started_at


def test_calculate_call_costs_handles_malformed_usage_safely():
    """calculate_call_costs guards against non-dict sections, strings,
    and negative quantities so malformed stored usage never crashes or returns
    negative costs."""
    from ee.voice.services.livekit.pricing import calculate_call_costs

    malformed = {
        "stt": 5,
        "llm": {"prompt_tokens": "500", "completion_tokens": -20},
        "tts": {"characters": -1000},
        "models": "not-a-dict",
    }
    costs = calculate_call_costs(malformed, duration_seconds=-30.0)
    assert costs["total"] >= 0
    assert costs["stt"] >= 0
    assert costs["llm"] >= 0
    assert costs["tts"] >= 0
    assert costs["storage"] >= 0


def test_simulator_metrics_read_from_livekit_top_level():
    """LiveKit bridge overhead adjustment reads provider_call_data.livekit.simulator_metrics
    (the path written by the agent worker) as well as legacy usage.simulator_metrics."""
    from ee.voice.temporal.activities.voice_large import (
        _extract_livekit_simulator_metrics,
        _livekit_bridge_overhead_ms,
    )

    worker_payload = {
        "livekit": {
            "simulator_metrics": {"endpointing": 120, "transcriber": 80},
            "usage": {"stt": {"duration": 10}},
        }
    }
    extracted = _extract_livekit_simulator_metrics(worker_payload)
    assert extracted == {"endpointing": 120, "transcriber": 80}
    assert _livekit_bridge_overhead_ms(extracted) == 200.0

    legacy_payload = {
        "livekit": {
            "usage": {
                "simulator_metrics": {"endpointing": 50, "transcriber": 25},
            }
        }
    }
    assert _extract_livekit_simulator_metrics(legacy_payload) == {
        "endpointing": 50,
        "transcriber": 25,
    }
    assert (
        _extract_livekit_simulator_metrics({"livekit": {"simulator_metrics": "bad"}})
        is None
    )

"""Tests for applying the call-result trust rule to non-Vapi providers,
eval-only reruns, and legacy readers.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from ee.voice.exceptions import CallDataFetchError, PermanentCallDataFetchError
from ee.voice.services.bland_service import BlandService
from ee.voice.services.livekit.service import LivekitService
from ee.voice.services.result_verification import (
    RESULT_UNAVAILABLE_REASON,
    RESULT_UNVERIFIED_REASON,
    provider_payload_matches_call_id,
    verify_stored_call_result_for_eval,
)
from ee.voice.services.retell_service import RetellService
from ee.voice.services.types.voice import CostBreakdown
from ee.voice.temporal.activities import voice_large, voice_xl
from ee.voice.temporal.workflows import call_execution_workflow as wf_mod
from simulate.models.test_execution import CallExecution, CallTranscript
from simulate.temporal.activities import xl as sim_xl
from simulate.temporal.constants import QUEUE_L, QUEUE_S, QUEUE_XL
from simulate.temporal.types.activities import (
    CalculateConversationMetricsInput,
    FetchAndPersistCallResultOutput,
    FetchClientCallInput,
    InitiateCallOutput,
    MonitorCallOutput,
    PrepareCallOutput,
    RunSimulateEvaluationsInput,
    RunToolCallEvaluationInput,
)
from simulate.temporal.types.call_execution import CallExecutionInput


@pytest.fixture
def call_execution(db, organization, workspace, user):
    from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from simulate.models import AgentDefinition, Scenarios
    from simulate.models.run_test import RunTest
    from simulate.models.simulator_agent import SimulatorAgent
    from simulate.models.test_execution import TestExecution

    agent_definition = AgentDefinition.objects.create(
        agent_name="Trust Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+18885550111",
        inbound=False,
        description="trust test agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator_agent = SimulatorAgent.objects.create(
        name="Sim",
        prompt="You are a simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="DS",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="situation")
    scenario = Scenarios.objects.create(
        name="Scn",
        description="d",
        source="s",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name="Trust Test Run",
        description="d",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
        enable_tool_evaluation=True,
    )
    test_exec = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )
    return CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario,
        phone_number="+16505550100",
        status=CallExecution.CallStatus.ONGOING,
        call_metadata={"call_direction": "outbound"},
    )


def test_provider_payload_matches_call_id_for_all_voice_providers():
    assert provider_payload_matches_call_id("vapi", {"id": "v-1"}, "v-1") is True
    assert provider_payload_matches_call_id("vapi", {"id": "v-2"}, "v-1") is False

    assert provider_payload_matches_call_id("bland", {"call_id": "b-1"}, "b-1") is True
    assert provider_payload_matches_call_id("bland", {"c_id": "b-1"}, "b-1") is True
    assert provider_payload_matches_call_id("bland", {"call_id": "b-2"}, "b-1") is False

    assert provider_payload_matches_call_id("retell", {"call_id": "r-1"}, "r-1") is True
    assert (
        provider_payload_matches_call_id("retell", {"call_id": "r-2"}, "r-1") is False
    )

    assert (
        provider_payload_matches_call_id("livekit", {"room_name": "call_1"}, "call_1")
        is True
    )
    assert (
        provider_payload_matches_call_id(
            "livekit", {"room_name": "call_1"}, "customer_call_1"
        )
        is True
    )
    assert (
        provider_payload_matches_call_id("livekit", {"room_name": "call_2"}, "call_1")
        is False
    )


def test_verify_stored_call_result_for_eval_rules():
    text_call = SimpleNamespace(
        simulation_call_type="text",
        ended_reason=RESULT_UNVERIFIED_REASON,
        service_provider_call_id="c-1",
        customer_call_id=None,
        provider_call_data={"bland": {"call_id": "other"}},
    )
    assert verify_stored_call_result_for_eval(text_call) is None

    unverified_reason_call = SimpleNamespace(
        simulation_call_type="voice",
        ended_reason=RESULT_UNAVAILABLE_REASON,
        service_provider_call_id="c-1",
        customer_call_id=None,
        provider_call_data={},
    )
    assert (
        verify_stored_call_result_for_eval(unverified_reason_call)
        == RESULT_UNVERIFIED_REASON
    )

    mismatched_bland = SimpleNamespace(
        simulation_call_type="voice",
        ended_reason="completed",
        service_provider_call_id="bland-1",
        customer_call_id="bland-1",
        provider_call_data={"bland": {"call_id": "bland-other"}},
    )
    assert (
        verify_stored_call_result_for_eval(mismatched_bland) == RESULT_UNVERIFIED_REASON
    )

    matching_livekit = SimpleNamespace(
        simulation_call_type="voice",
        ended_reason="completed",
        service_provider_call_id="customer_call_42",
        customer_call_id=None,
        provider_call_data={"livekit": {"room_name": "call_42"}},
    )
    assert verify_stored_call_result_for_eval(matching_livekit) is None


def _outbound_phone_call(provider_blocks, *, room_name="call_42", outbound_sip=True):
    """An outbound phone call placed by a LiveKit simulator, as the room setup
    and the customer provider's result write it: both ids are the provider's."""
    livekit = {
        "backend_url": "https://backend.example",
        "room_name": room_name,
        "workflow_id": "call-exec-42",
    }
    if outbound_sip is not None:
        livekit["outbound_sip"] = outbound_sip
    return SimpleNamespace(
        simulation_call_type="voice",
        ended_reason="completed",
        service_provider_call_id="provider-1",
        customer_call_id="provider-1",
        provider_call_data={"livekit": livekit, **provider_blocks},
    )


@pytest.mark.parametrize("room_name", ["call_42", "sip__+15550009999_a1b2"])
@pytest.mark.parametrize(
    "provider_blocks",
    [
        {"vapi": {"id": "provider-1"}},
        {"bland": {"call_id": "provider-1"}},
        {"retell": {"call_id": "provider-1"}},
    ],
)
def test_outbound_phone_result_is_verified_by_the_customer_provider(
    provider_blocks, room_name
):
    call = _outbound_phone_call(provider_blocks, room_name=room_name)
    assert verify_stored_call_result_for_eval(call) is None


@pytest.mark.parametrize(
    "provider_blocks",
    [
        pytest.param({}, id="no-provider-result"),
        pytest.param({"vapi": {"id": "provider-2"}}, id="another-call"),
        pytest.param({"vapi": {"status": "ended"}}, id="result-without-an-id"),
        pytest.param(
            {"vapi": {"id": "provider-1"}, "retell": {"call_id": "provider-2"}},
            id="one-of-two-is-another-call",
        ),
    ],
)
def test_outbound_phone_room_alone_does_not_verify_a_result(provider_blocks):
    call = _outbound_phone_call(provider_blocks)
    assert verify_stored_call_result_for_eval(call) == RESULT_UNVERIFIED_REASON


@pytest.mark.parametrize("outbound_sip", [None, False, "true", 1])
def test_a_room_not_set_up_for_an_outbound_phone_call_must_match(outbound_sip):
    call = _outbound_phone_call(
        {"vapi": {"id": "provider-1"}}, outbound_sip=outbound_sip
    )
    assert verify_stored_call_result_for_eval(call) == RESULT_UNVERIFIED_REASON


@pytest.mark.django_db(transaction=True)
async def test_bland_rejects_mismatched_payload_and_skips_recordings_and_costs(
    call_execution,
):
    other_payload = {
        "call_id": "bland-other",
        "status": "completed",
        "price": 1.25,
        "recording_url": "https://bland.example/rec.mp3",
        "transcripts": [{"user": "assistant", "text": "Wrong call"}],
    }
    service = BlandService(api_key="test-key")
    with (
        patch.object(BlandService, "_get_call", return_value=other_payload),
        pytest.raises(PermanentCallDataFetchError),
    ):
        await service.fetch_and_store_call_data(
            call_execution_id=str(call_execution.id),
            provider_call_id="bland-initiated",
            status="analyzing",
            require_verified=True,
        )

    @sync_to_async
    def _seed_other_and_check():
        call = CallExecution.objects.get(id=call_execution.id)
        assert not (call.provider_call_data or {}).get("bland")
        call.provider_call_data = {"bland": other_payload}
        call.save(update_fields=["provider_call_data"])

    await _seed_other_and_check()

    with patch(
        "simulate.temporal.utils.async_storage.convert_audio_url_to_s3_async_with_size"
    ) as mock_convert:
        urls = await service.extract_and_persist_recordings(
            str(call_execution.id),
            expected_provider_call_id="bland-initiated",
        )
    assert urls.recording_url is None
    mock_convert.assert_not_called()

    costs = await service.extract_verified_costs(
        str(call_execution.id), "bland-initiated"
    )
    assert costs is None

    verified_costs = await service.extract_verified_costs(
        str(call_execution.id), "bland-other"
    )
    assert verified_costs is not None
    assert verified_costs.total == 1.25


@pytest.mark.django_db(transaction=True)
async def test_retell_rejects_mismatched_payload_and_skips_recordings_and_costs(
    call_execution,
):
    other_payload = {
        "call_id": "retell-other",
        "call_status": "ended",
        "recording_url": "https://retell.example/rec.wav",
        "call_cost": {"combined_cost": 50},
        "transcript_with_tool_calls": [{"role": "agent", "content": "Wrong call"}],
    }
    service = RetellService(api_key="test-key")
    with (
        patch.object(RetellService, "_get_call", return_value=other_payload),
        pytest.raises(PermanentCallDataFetchError),
    ):
        await service.fetch_and_store_call_data(
            call_execution_id=str(call_execution.id),
            provider_call_id="retell-initiated",
            status="analyzing",
            require_verified=True,
        )

    @sync_to_async
    def _seed_other():
        call = CallExecution.objects.get(id=call_execution.id)
        assert not (call.provider_call_data or {}).get("retell")
        call.provider_call_data = {"retell": other_payload}
        call.save(update_fields=["provider_call_data"])

    await _seed_other()

    with patch(
        "simulate.temporal.utils.async_storage.convert_audio_url_to_s3_async_with_size"
    ) as mock_convert:
        urls = await service.extract_and_persist_recordings(
            str(call_execution.id),
            expected_provider_call_id="retell-initiated",
        )
    assert urls.recording_url is None
    mock_convert.assert_not_called()

    assert (
        await service.extract_verified_costs(str(call_execution.id), "retell-initiated")
        is None
    )
    matched = await service.extract_verified_costs(
        str(call_execution.id), "retell-other"
    )
    assert matched is not None
    assert matched.total == 0.5


@pytest.mark.django_db(transaction=True)
async def test_livekit_skips_recordings_and_costs_for_other_room(call_execution):
    @sync_to_async
    def _seed():
        call_execution.provider_call_data = {
            "livekit": {
                "room_name": "call_other_room",
                "egress_id": "EG_123",
                "usage": {"stt": {"duration_seconds": 10}},
            }
        }
        call_execution.save(update_fields=["provider_call_data"])

    await _seed()

    service = LivekitService()
    with patch.object(LivekitService, "_create_api") as mock_api:
        urls = await service.extract_and_persist_recordings(
            str(call_execution.id),
            expected_provider_call_id="call_initiated_room",
        )
    assert urls.recording_url is None
    mock_api.assert_not_called()

    assert (
        await service.extract_verified_costs(
            str(call_execution.id), "call_initiated_room"
        )
        is None
    )

    with patch.object(
        LivekitService,
        "extract_costs",
        new=AsyncMock(return_value=CostBreakdown(total=0.33)),
    ) as mock_costs:
        matched = await service.extract_verified_costs(
            str(call_execution.id), "customer_call_other_room"
        )
    assert matched is not None
    assert matched.total == 0.33
    mock_costs.assert_awaited_once_with(str(call_execution.id))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("provider", "client_provider", "payload", "expected_id", "wrong_id"),
    [
        (
            "vapi",
            "bland",
            {
                "bland": {
                    "call_id": "bland-1",
                    "transcripts": [
                        {
                            "user": "assistant",
                            "text": "Hello",
                            "created_at": "2026-12-10T10:00:00Z",
                        },
                        {
                            "user": "user",
                            "text": "Hi there",
                            "created_at": "2026-12-10T10:00:02Z",
                        },
                    ],
                }
            },
            "bland-1",
            "bland-wrong",
        ),
        (
            "vapi",
            "retell",
            {
                "retell": {
                    "call_id": "retell-1",
                    "transcript_with_tool_calls": [
                        {
                            "role": "agent",
                            "content": "Hello",
                            "words": [{"start": 0.0, "end": 0.5}],
                        },
                        {
                            "role": "user",
                            "content": "Hi there",
                            "words": [{"start": 1.0, "end": 1.5}],
                        },
                    ],
                }
            },
            "retell-1",
            "retell-wrong",
        ),
        (
            "livekit",
            None,
            {"livekit": {"room_name": "call_lk_1"}},
            "call_lk_1",
            "call_lk_wrong",
        ),
    ],
)
async def test_calculate_conversation_metrics_enforces_expected_id_for_non_vapi(
    call_execution, provider, client_provider, payload, expected_id, wrong_id
):
    @sync_to_async
    def _seed():
        call_execution.provider_call_data = payload
        call_execution.save(update_fields=["provider_call_data"])
        if provider == "livekit":
            CallTranscript.objects.create(
                call_execution=call_execution,
                speaker_role=CallTranscript.SpeakerRole.USER,
                content="Hello",
                start_time_ms=0,
                end_time_ms=500,
            )
            CallTranscript.objects.create(
                call_execution=call_execution,
                speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
                content="Hi there",
                start_time_ms=1000,
                end_time_ms=1500,
            )

    await _seed()

    with patch.object(voice_large.activity, "logger", MagicMock()):
        await voice_large.calculate_conversation_metrics(
            CalculateConversationMetricsInput(
                call_id=str(call_execution.id),
                is_outbound=bool(client_provider),
                provider=provider,
                client_provider=client_provider,
                expected_provider_call_id=wrong_id,
            )
        )

    @sync_to_async
    def _read_metrics():
        return CallExecution.objects.get(id=call_execution.id).customer_latency_metrics

    assert await _read_metrics() is None

    with patch.object(voice_large.activity, "logger", MagicMock()):
        await voice_large.calculate_conversation_metrics(
            CalculateConversationMetricsInput(
                call_id=str(call_execution.id),
                is_outbound=bool(client_provider),
                provider=provider,
                client_provider=client_provider,
                expected_provider_call_id=expected_id,
            )
        )

    assert await _read_metrics() is not None


class _NoopHeartbeater:
    def __init__(self, *args, **kwargs):
        self.details = ()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.django_db(transaction=True)
async def test_eval_activities_refuse_unverified_and_mismatched_results(call_execution):
    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models import SimulateEvalConfig

    @sync_to_async
    def _seed_unverified():
        run_test = call_execution.test_execution.run_test
        template = EvalTemplate.objects.create(
            name="trust-test-eval",
            organization=run_test.organization,
            workspace=run_test.workspace,
            owner="user",
            config={"output": "Pass/Fail"},
        )
        for name in ("Resolved", "Polite"):
            configs[name] = str(
                SimulateEvalConfig.objects.create(
                    name=name,
                    eval_template=template,
                    run_test=run_test,
                    mapping={"conversation": "transcript"},
                    config={},
                ).id
            )
        # A score the call already holds is not taken away by the refusal.
        call_execution.eval_outputs = {configs["Polite"]: stored_verdict}
        call_execution.service_provider_call_id = "retell-initiated"
        call_execution.customer_call_id = "retell-initiated"
        call_execution.provider_call_data = {
            "retell": {"call_id": "retell-other"},
        }
        call_execution.save(
            update_fields=[
                "service_provider_call_id",
                "customer_call_id",
                "provider_call_data",
                "eval_outputs",
            ]
        )

    configs: dict[str, str] = {}
    stored_verdict = {
        "name": "Polite",
        "output": "Passed",
        "output_type": "Pass/Fail",
        "status": "Completed",
        "reason": "Polite throughout",
    }
    await _seed_unverified()

    with (
        patch.object(sim_xl.activity, "logger", MagicMock()),
        patch.object(sim_xl.activity, "is_cancelled", return_value=False),
        patch("tfc.temporal.common.heartbeat.Heartbeater", _NoopHeartbeater),
        patch.object(sim_xl, "_run_evaluations_standalone") as mock_eval,
        patch.object(sim_xl, "_run_tool_evaluation_standalone") as mock_tool_eval,
    ):
        eval_out = await sim_xl.run_simulate_evaluations(
            RunSimulateEvaluationsInput(
                call_execution_id=str(call_execution.id),
                skip_existing=False,
            )
        )
        tool_out = await sim_xl.run_tool_call_evaluation(
            RunToolCallEvaluationInput(
                call_execution_id=str(call_execution.id),
            )
        )

    assert eval_out.success is False
    assert eval_out.error == RESULT_UNVERIFIED_REASON
    assert tool_out.success is False
    assert tool_out.error == RESULT_UNVERIFIED_REASON
    mock_eval.assert_not_called()
    mock_tool_eval.assert_not_called()

    # The call workflow completes the call after this, so the empty score has to
    # say itself why it is empty.
    await sync_to_async(call_execution.refresh_from_db)()
    refused = call_execution.eval_outputs[configs["Resolved"]]
    assert refused["status"] == "skipped"
    assert refused["output"] is None
    assert refused["reason"] == RESULT_UNVERIFIED_REASON
    assert call_execution.eval_outputs[configs["Polite"]] == stored_verdict
    assert call_execution.call_metadata["eval_completed"] is True


@pytest.mark.django_db(transaction=True)
async def test_legacy_fetch_client_call_data_refuses_mismatched_call_id(call_execution):
    @sync_to_async
    def _seed():
        call_execution.customer_call_id = "vapi-expected"
        call_execution.provider_call_data = {"livekit": {"room_name": "call_lk_1"}}
        call_execution.save(update_fields=["customer_call_id", "provider_call_data"])

    await _seed()

    fake_call_data = SimpleNamespace(
        call_id="vapi-other",
        raw_log={"vapi": {"id": "vapi-other"}},
        performance_metrics={},
        analysis_data={},
        summary="wrong",
    )
    fake_manager = MagicMock()
    fake_manager.get_call_async = AsyncMock(return_value=fake_call_data)
    fake_manager.get_customer_metrics = MagicMock(
        return_value=SimpleNamespace(
            system_metrics={}, cost_breakdown={}, total_cost=0.0
        )
    )
    fake_manager.get_recording_urls = MagicMock(return_value={})

    with (
        patch.object(voice_xl.activity, "logger", MagicMock()),
        patch("tfc.temporal.common.heartbeat.Heartbeater", _NoopHeartbeater),
        patch(
            "ee.voice.services.voice_service_manager.VoiceServiceManager",
            return_value=fake_manager,
        ),
    ):
        out = await voice_xl.fetch_client_call_data(
            FetchClientCallInput(
                call_id=str(call_execution.id),
                call_type="outbound",
                client_provider="vapi",
                client_api_key="cust-key",
            )
        )

    assert out.success is False
    assert "must match" in (out.error or "")


@pytest.mark.django_db(transaction=True)
async def test_fetch_verified_client_call_data_accepts_verified_livekit_primary(
    call_execution,
):
    @sync_to_async
    def _seed():
        call_execution.started_at = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)
        call_execution.provider_call_data = {"livekit": {"room_name": "call_lk_99"}}
        call_execution.save(update_fields=["started_at", "provider_call_data"])

    await _seed()

    with (
        patch.object(voice_xl.activity, "logger", MagicMock()),
        patch("tfc.temporal.common.heartbeat.Heartbeater", _NoopHeartbeater),
        patch(
            "ee.voice.services.vapi_service.VapiService.find_client_call",
            return_value=None,
        ) as mock_find,
    ):
        out_mismatch = await voice_xl.fetch_verified_client_call_data(
            FetchClientCallInput(
                call_id=str(call_execution.id),
                call_type="inbound",
                client_provider="vapi",
                client_api_key="cust-key",
                expected_provider_call_id="call_lk_wrong",
                read_initiated_call=False,
            )
        )
        assert out_mismatch.success is False
        assert "must match" in (out_mismatch.error or "")
        mock_find.assert_not_called()

        out_match = await voice_xl.fetch_verified_client_call_data(
            FetchClientCallInput(
                call_id=str(call_execution.id),
                call_type="inbound",
                client_provider="vapi",
                client_api_key="cust-key",
                expected_provider_call_id="call_lk_99",
                read_initiated_call=False,
            )
        )
        assert out_match.success is False
        assert out_match.error == "Could not find matching client call"
        mock_find.assert_called_once()


async def _run_livekit_call_whose_read_returns_no_id(**result_fields):
    """Run one LiveKit call; return its result and the activities it ran."""
    scheduled: list[str] = []

    @activity.defn(name="prepare_call")
    async def prepare_call(_arg):
        scheduled.append("prepare_call")
        return PrepareCallOutput(
            is_outbound=False,
            provider="livekit",
            client_provider="livekit",
        )

    @activity.defn(name="acquire_phone_number")
    async def acquire_phone_number(_arg):
        return {
            "success": True,
            "phone_number_id": "pn-1",
            "phone_number": "+18885550111",
        }

    @activity.defn(name="release_phone_number")
    async def release_phone_number(_arg):
        return None

    @activity.defn(name="check_native_run_credit_limit")
    async def check_native_run_credit_limit(_arg):
        return {"allowed": True}

    @activity.defn(name="check_call_balance")
    async def check_call_balance(_arg):
        return {"sufficient": True, "current_balance": 100.0}

    @activity.defn(name="persist_processing_skip_state")
    async def persist_processing_skip_state(_arg):
        return None

    @activity.defn(name="request_call_slot")
    async def request_call_slot(_arg):
        return None

    @activity.defn(name="initiate_call")
    async def initiate_call(_arg):
        scheduled.append("initiate_call")
        return InitiateCallOutput(success=True, provider_call_id="call_lk_initiated_1")

    @activity.defn(name="update_call_status")
    async def update_call_status(_arg):
        scheduled.append("update_call_status")
        return None

    @activity.defn(name="monitor_call_until_complete")
    async def monitor_call_until_complete(_arg):
        scheduled.append("monitor_call_until_complete")
        return MonitorCallOutput(success=True, status="completed", duration_seconds=45)

    @activity.defn(name="release_call_slot")
    async def release_call_slot(_arg):
        scheduled.append("release_call_slot")
        return None

    @activity.defn(name="report_workflow_error")
    async def report_workflow_error(_arg):
        scheduled.append("report_workflow_error")
        return None

    @activity.defn(name="signal_call_analyzing")
    async def signal_call_analyzing(_arg):
        scheduled.append("signal_call_analyzing")
        return None

    @activity.defn(name="fetch_and_persist_call_result")
    async def fetch_and_persist_call_result(_arg):
        scheduled.append("fetch_and_persist_call_result")
        return FetchAndPersistCallResultOutput(
            success=True,
            message_count=2,
            has_agent_message=True,
            has_customer_message=True,
            verified_provider_call_id=None,
            **result_fields,
        )

    @activity.defn(name="deduct_call_cost")
    async def deduct_call_cost(_arg):
        scheduled.append("deduct_call_cost")
        return None

    @activity.defn(name="calculate_conversation_metrics")
    async def calculate_conversation_metrics(_arg):
        scheduled.append("calculate_conversation_metrics")
        return None

    @activity.defn(name="run_simulate_evaluations")
    async def run_simulate_evaluations(_arg):
        scheduled.append("run_simulate_evaluations")
        return {"success": True}

    @activity.defn(name="run_tool_call_evaluation")
    async def run_tool_call_evaluation(_arg):
        scheduled.append("run_tool_call_evaluation")
        return {"success": True}

    @activity.defn(name="calculate_voice_csat_score")
    async def calculate_voice_csat_score(_arg):
        scheduled.append("calculate_voice_csat_score")
        return {"success": True}

    @activity.defn(name="persist_skipped_evaluations")
    async def persist_skipped_evaluations(_arg):
        scheduled.append("persist_skipped_evaluations")
        return None

    @activity.defn(name="signal_call_completed")
    async def signal_call_completed(_arg):
        scheduled.append("signal_call_completed")
        return None

    all_activities = [
        prepare_call,
        acquire_phone_number,
        release_phone_number,
        check_native_run_credit_limit,
        check_call_balance,
        persist_processing_skip_state,
        request_call_slot,
        initiate_call,
        update_call_status,
        monitor_call_until_complete,
        release_call_slot,
        report_workflow_error,
        signal_call_analyzing,
        fetch_and_persist_call_result,
        deduct_call_cost,
        calculate_conversation_metrics,
        run_simulate_evaluations,
        run_tool_call_evaluation,
        calculate_voice_csat_score,
        persist_skipped_evaluations,
        signal_call_completed,
    ]

    async with await WorkflowEnvironment.start_time_skipping() as env:
        workers = [
            Worker(
                env.client,
                task_queue=q,
                workflows=[wf_mod.CallExecutionWorkflow] if q == QUEUE_S else [],
                activities=all_activities,
                workflow_runner=UnsandboxedWorkflowRunner(),
            )
            for q in (QUEUE_S, QUEUE_L, QUEUE_XL)
        ]
        async with workers[0], workers[1], workers[2]:
            handle = await env.client.start_workflow(
                wf_mod.CallExecutionWorkflow.run,
                CallExecutionInput("call-1", "org-1", "ws-1", "parent-wf", "test-1"),
                id="wf-unverified-bland-1",
                task_queue=QUEUE_S,
            )
            await handle.signal(wf_mod.CallExecutionWorkflow.slot_granted, "call-1")
            await handle.signal(
                wf_mod.CallExecutionWorkflow.call_ended,
                args=["completed", 45, "completed", ""],
            )
            result = await handle.result()

    return result, scheduled


async def test_workflow_unverified_non_vapi_result_bills_and_derives_nothing():
    result, scheduled = await _run_livekit_call_whose_read_returns_no_id(
        result_id_checked=True
    )

    assert result.status == "failed"
    assert result.error == RESULT_UNVERIFIED_REASON
    assert "deduct_call_cost" in scheduled
    assert "calculate_conversation_metrics" not in scheduled
    assert "run_simulate_evaluations" not in scheduled
    assert "calculate_voice_csat_score" not in scheduled


async def test_workflow_evaluates_a_non_vapi_result_an_earlier_worker_stored():
    # An earlier worker checks the id for Vapi only and does not send
    # result_id_checked, so no id says nothing about this LiveKit result.
    result, scheduled = await _run_livekit_call_whose_read_returns_no_id()

    assert result.status == "completed"
    assert scheduled.count("deduct_call_cost") == 1
    assert "calculate_conversation_metrics" in scheduled
    assert "run_simulate_evaluations" in scheduled
    assert "run_tool_call_evaluation" in scheduled
    assert "calculate_voice_csat_score" in scheduled


def test_call_data_fetch_error_hierarchy():
    assert issubclass(CallDataFetchError, Exception)
    assert issubclass(PermanentCallDataFetchError, CallDataFetchError)

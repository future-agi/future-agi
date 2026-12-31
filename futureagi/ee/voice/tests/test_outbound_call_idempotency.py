"""Tests for outbound call idempotency at the initiate_call activity boundary.

Covers:
  1. Retry after a recorded dial short-circuits uniformly across customer
     providers (VAPI, Bland, Retell) without repeating system setup or
     calling create_outbound_call a second time.
  2. Ambiguous mid-POST failures (ReadTimeout, HTTP 5xx, HTTP 408) leave the
     persisted in-flight marker in place so retries cannot double-dial, while
     a later attempt still recovers once the original call ID is recorded.
  3. Confirmed pre-dial rejections (HTTP 429, HTTP 400) and errors before the
     provider was asked to dial clear the in-flight claim so a Temporal retry
     can place the call once.
  4. Reruns on the same CallExecution row with a fresh workflow_run_id dial
     normally under a fresh run key.
  5. Overlapping attempts that pass the pre-check concurrently are serialized
     by the atomic claim before the provider POST.
  6. A post-dial persistence error still returns the live provider_call_id
     while keeping the in-flight marker in place.
  7. Step-1 setup failures write no marker, and inbound calls stay untouched.
"""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
from asgiref.sync import sync_to_async
from django.db import connections
from temporalio.testing import ActivityEnvironment

from ee.voice.exceptions import CallNotPlacedError, VapiApiError
from ee.voice.services.types.voice import CallResult, OutboundCallResult
from ee.voice.temporal.activities import voice_large
from simulate.models.test_execution import CallExecution
from simulate.temporal.types.activities import InitiateCallInput
from tracer.models.observability_provider import ProviderChoices

pytestmark = pytest.mark.requires_ee


def _activity_env(
    *, workflow_run_id: str = "run-1", attempt: int = 1
) -> ActivityEnvironment:
    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        workflow_run_id=workflow_run_id,
        attempt=attempt,
    )
    return env


def _outbound_input(
    call_id: str,
    *,
    client_provider: str = "bland",
    provider: str = "vapi",
    workflow_id: str = "call-exec-1",
) -> InitiateCallInput:
    return InitiateCallInput(
        call_id=call_id,
        call_data={
            "call_id": call_id,
            "call_type": "outbound",
            "customer_phone_number": "+16505550100",
        },
        system_prompt="You are a test caller.",
        voice_settings={"language": "en-US"},
        metadata={"workflow_id": workflow_id},
        provider=provider,
        phone_number="+16505550100",
        provider_phone_id="phone-1",
        user_api_key="customer-secret-key",
        user_assistant_id="customer-asst-1",
        user_phone_number="+18885550111",
        client_provider=client_provider,
        connection_type=None,
    )


def _make_vsm_factory(
    *,
    setup_mock: MagicMock,
    create_outbound_mock: MagicMock,
    inbound_mock: MagicMock | None = None,
):
    """Build a VoiceServiceManager stub separating system and customer calls."""
    seen_customer_providers: list[ProviderChoices] = []

    def _factory(
        api_key: str = "",
        system_voice_provider: ProviderChoices = ProviderChoices.VAPI,
    ) -> Any:
        if api_key:
            seen_customer_providers.append(system_voice_provider)
            engine = SimpleNamespace(create_outbound_call=create_outbound_mock)
            return SimpleNamespace(engine=engine)
        return SimpleNamespace(
            initiate_outbound_call=setup_mock,
            initiate_inbound_call=inbound_mock or MagicMock(),
            engine=SimpleNamespace(),
        )

    return _factory, seen_customer_providers


@sync_to_async
def _reload_call(call_id: Any) -> CallExecution:
    return CallExecution.objects.get(id=call_id)


# ---------------------------------------------------------------------------
# DB fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def agent_definition(db, organization, workspace):
    from simulate.models import AgentDefinition

    return AgentDefinition.objects.create(
        agent_name="Outbound Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+18885550111",
        inbound=False,
        description="outbound test agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    from simulate.models.simulator_agent import SimulatorAgent

    return SimulatorAgent.objects.create(
        name="Sim",
        prompt="You are a simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def scenario(db, organization, workspace, user, agent_definition):
    from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from simulate.models import Scenarios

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
    return Scenarios.objects.create(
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


@pytest.fixture
def call_execution(
    db, organization, workspace, agent_definition, simulator_agent, scenario
):
    from simulate.models.run_test import RunTest
    from simulate.models.test_execution import TestExecution

    run_test = RunTest.objects.create(
        name="RT",
        description="d",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    te = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )
    return CallExecution.objects.create(
        test_execution=te,
        scenario=scenario,
        phone_number="+16505550100",
        status=CallExecution.CallStatus.PENDING,
        call_metadata={"call_direction": "outbound", "row_id": "row-1"},
    )


# ---------------------------------------------------------------------------
# Cross-provider retry short-circuit after a recorded dial
# ---------------------------------------------------------------------------
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("client_provider", ["vapi", "bland", "retell"])
async def test_retry_after_recorded_dial_short_circuits_all_providers(
    call_execution, client_provider
):
    setup_mock = MagicMock(
        return_value=OutboundCallResult(
            success=True,
            assistant_id="sim-asst-1",
            phone_number_id="phone-1",
            phone_number="+16505550100",
        )
    )
    dialed_id = f"{client_provider}-call-1"
    create_mock = MagicMock(return_value={"id": dialed_id, "status": "success"})
    vsm_factory, seen_providers = _make_vsm_factory(
        setup_mock=setup_mock, create_outbound_mock=create_mock
    )
    activity_input = _outbound_input(
        str(call_execution.id), client_provider=client_provider
    )

    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        side_effect=vsm_factory,
    ):
        first = await _activity_env(workflow_run_id="run-1", attempt=1).run(
            voice_large.initiate_call, activity_input
        )
        second = await _activity_env(workflow_run_id="run-1", attempt=2).run(
            voice_large.initiate_call, activity_input
        )

    assert first.success is True
    assert first.provider_call_id == dialed_id
    assert second.success is True
    assert second.provider_call_id == dialed_id
    assert second.provider_data["assistant_id"] == "sim-asst-1"
    assert second.provider_data["phone_number"] == "+16505550100"
    assert second.provider_data["trigger_response"] == {"id": dialed_id}

    # Both system setup and the customer provider POST happen strictly once.
    assert setup_mock.call_count == 1
    assert create_mock.call_count == 1
    assert seen_providers == [ProviderChoices(client_provider)]

    stored = await _reload_call(call_execution.id)
    assert stored.customer_call_id == dialed_id
    assert stored.call_metadata["call_direction"] == "outbound"
    assert stored.call_metadata["row_id"] == "row-1"
    marker = stored.call_metadata[voice_large._OUTBOUND_DIAL_MARKER_KEY]
    assert marker == {
        "state": voice_large._DIAL_STATE_DIALED,
        "run_key": "run-1",
        "client_provider": client_provider,
        "provider_call_id": dialed_id,
        "assistant_id": "sim-asst-1",
        "phone_number": "+16505550100",
    }


# ---------------------------------------------------------------------------
# Mid-POST crash / ambiguous failure blocks duplicate dial and recovers later
# ---------------------------------------------------------------------------
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("client_provider", ["vapi", "bland"])
async def test_mid_post_timeout_keeps_in_flight_marker_and_blocks_double_dial(
    call_execution, client_provider
):
    seen_pre_dial_marker: list[dict[str, Any] | None] = []

    def _timeout_after_post(**_kwargs: Any) -> dict[str, Any]:
        try:
            row = CallExecution.objects.get(id=call_execution.id)
            seen_pre_dial_marker.append(
                row.call_metadata.get(voice_large._OUTBOUND_DIAL_MARKER_KEY)
            )
        finally:
            connections.close_all()
        raise requests.exceptions.ReadTimeout("timed out after provider POST")

    setup_mock = MagicMock(
        return_value=OutboundCallResult(
            success=True,
            assistant_id="sim-asst-2",
            phone_number_id="phone-1",
            phone_number="+16505550100",
        )
    )
    create_mock = MagicMock(side_effect=_timeout_after_post)
    vsm_factory, _ = _make_vsm_factory(
        setup_mock=setup_mock, create_outbound_mock=create_mock
    )
    activity_input = _outbound_input(
        str(call_execution.id), client_provider=client_provider
    )

    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        side_effect=vsm_factory,
    ):
        with pytest.raises(requests.exceptions.ReadTimeout):
            await _activity_env(workflow_run_id="run-1", attempt=1).run(
                voice_large.initiate_call, activity_input
            )

        # In-flight marker was persisted BEFORE the provider POST ran.
        assert len(seen_pre_dial_marker) == 1
        assert seen_pre_dial_marker[0] is not None
        assert seen_pre_dial_marker[0]["state"] == voice_large._DIAL_STATE_IN_FLIGHT

        # Retry sees the in-flight marker and skips dialing a second time.
        with pytest.raises(RuntimeError, match="already in progress"):
            await _activity_env(workflow_run_id="run-1", attempt=2).run(
                voice_large.initiate_call, activity_input
            )

        assert setup_mock.call_count == 1
        assert create_mock.call_count == 1

        # If the first worker finishes recording the call ID before the next
        # Temporal attempt, attempt 3 recovers cleanly without dialing again.
        await sync_to_async(voice_large._record_outbound_dial_result)(
            call_id=str(call_execution.id),
            run_key="run-1",
            client_provider=client_provider,
            provider_call_id="late-call-1",
            assistant_id="sim-asst-2",
            phone_number="+16505550100",
        )

        recovered = await _activity_env(workflow_run_id="run-1", attempt=3).run(
            voice_large.initiate_call, activity_input
        )

    assert recovered.success is True
    assert recovered.provider_call_id == "late-call-1"
    assert setup_mock.call_count == 1
    assert create_mock.call_count == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "ambiguous_error",
    [
        VapiApiError(
            message="Bad Gateway",
            status_code=502,
            action="create outbound call",
        ),
        requests.HTTPError(
            "Request Timeout",
            response=SimpleNamespace(status_code=408),
        ),
        RuntimeError("Bland rejected the outbound call (503): unavailable"),
    ],
)
async def test_ambiguous_provider_errors_keep_marker_and_prevent_second_dial(
    call_execution, ambiguous_error
):
    setup_mock = MagicMock(
        return_value=OutboundCallResult(
            success=True,
            assistant_id="sim-asst-3",
            phone_number_id="phone-1",
            phone_number="+16505550100",
        )
    )
    create_mock = MagicMock(side_effect=ambiguous_error)
    vsm_factory, _ = _make_vsm_factory(
        setup_mock=setup_mock, create_outbound_mock=create_mock
    )
    activity_input = _outbound_input(str(call_execution.id), client_provider="vapi")

    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        side_effect=vsm_factory,
    ):
        with pytest.raises(type(ambiguous_error)):
            await _activity_env(workflow_run_id="run-1", attempt=1).run(
                voice_large.initiate_call, activity_input
            )

        with pytest.raises(RuntimeError, match="already in progress"):
            await _activity_env(workflow_run_id="run-1", attempt=2).run(
                voice_large.initiate_call, activity_input
            )

    assert create_mock.call_count == 1
    stored = await _reload_call(call_execution.id)
    marker = stored.call_metadata[voice_large._OUTBOUND_DIAL_MARKER_KEY]
    assert marker["state"] == voice_large._DIAL_STATE_IN_FLIGHT


# ---------------------------------------------------------------------------
# Confirmed pre-dial 4xx rejections release the claim for Temporal retry
# ---------------------------------------------------------------------------
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "rejection_error",
    [
        requests.HTTPError(
            "Rate limit exceeded.",
            response=SimpleNamespace(status_code=429),
        ),
        VapiApiError(
            message="Bad Request",
            status_code=400,
            action="create outbound call",
        ),
        CallNotPlacedError("Phone number +18885550111 not found"),
    ],
)
async def test_confirmed_pre_dial_4xx_clears_claim_so_retry_succeeds(
    call_execution, rejection_error
):
    setup_mock = MagicMock(
        return_value=OutboundCallResult(
            success=True,
            assistant_id="sim-asst-4",
            phone_number_id="phone-1",
            phone_number="+16505550100",
        )
    )
    create_mock = MagicMock(
        side_effect=[rejection_error, {"id": "retry-ok-call", "status": "success"}]
    )
    vsm_factory, _ = _make_vsm_factory(
        setup_mock=setup_mock, create_outbound_mock=create_mock
    )
    activity_input = _outbound_input(str(call_execution.id), client_provider="bland")

    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        side_effect=vsm_factory,
    ):
        with pytest.raises(type(rejection_error)):
            await _activity_env(workflow_run_id="run-1", attempt=1).run(
                voice_large.initiate_call, activity_input
            )

        after_4xx = await _reload_call(call_execution.id)
        assert voice_large._OUTBOUND_DIAL_MARKER_KEY not in after_4xx.call_metadata

        second = await _activity_env(workflow_run_id="run-1", attempt=2).run(
            voice_large.initiate_call, activity_input
        )
        third = await _activity_env(workflow_run_id="run-1", attempt=3).run(
            voice_large.initiate_call, activity_input
        )

    assert second.success is True
    assert second.provider_call_id == "retry-ok-call"
    assert third.success is True
    assert third.provider_call_id == "retry-ok-call"
    # Attempt 1 failed with 4xx, attempt 2 succeeded, attempt 3 short-circuited.
    assert create_mock.call_count == 2


# ---------------------------------------------------------------------------
# Rerun on the same CallExecution row uses a fresh workflow_run_id
# ---------------------------------------------------------------------------
@pytest.mark.django_db(transaction=True)
async def test_rerun_with_new_workflow_run_id_dials_fresh_call(call_execution):
    setup_mock = MagicMock(
        return_value=OutboundCallResult(
            success=True,
            assistant_id="sim-asst-5",
            phone_number_id="phone-1",
            phone_number="+16505550100",
        )
    )
    create_mock = MagicMock(side_effect=[{"id": "call-run-1"}, {"id": "call-run-2"}])
    vsm_factory, _ = _make_vsm_factory(
        setup_mock=setup_mock, create_outbound_mock=create_mock
    )

    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        side_effect=vsm_factory,
    ):
        run1 = await _activity_env(workflow_run_id="run-1", attempt=1).run(
            voice_large.initiate_call,
            _outbound_input(str(call_execution.id), workflow_id="call-exec-1"),
        )
        run2 = await _activity_env(workflow_run_id="run-2", attempt=1).run(
            voice_large.initiate_call,
            _outbound_input(str(call_execution.id), workflow_id="call-exec-rerun-1"),
        )
        run2_retry = await _activity_env(workflow_run_id="run-2", attempt=2).run(
            voice_large.initiate_call,
            _outbound_input(str(call_execution.id), workflow_id="call-exec-rerun-1"),
        )

    assert run1.provider_call_id == "call-run-1"
    assert run2.provider_call_id == "call-run-2"
    assert run2_retry.provider_call_id == "call-run-2"
    assert create_mock.call_count == 2

    stored = await _reload_call(call_execution.id)
    assert stored.customer_call_id == "call-run-2"
    marker = stored.call_metadata[voice_large._OUTBOUND_DIAL_MARKER_KEY]
    assert marker["run_key"] == "run-2"
    assert marker["provider_call_id"] == "call-run-2"


# ---------------------------------------------------------------------------
# Concurrent race after pre-check is serialized by _claim_outbound_dial
# ---------------------------------------------------------------------------
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("raced_state", ["dialed", "dialing"])
async def test_atomic_claim_blocks_concurrent_race_before_provider_post(
    call_execution, raced_state
):
    def _setup_with_concurrent_writer(_inp: Any) -> OutboundCallResult:
        # Simulate another worker winning the claim while this attempt was in
        # system-side setup (after both passed the initial pre-check).
        try:
            voice_large._claim_outbound_dial(
                call_id=str(call_execution.id),
                run_key="run-race",
                client_provider="vapi",
                assistant_id="winner-asst",
                phone_number="+16505550100",
            )
            if raced_state == "dialed":
                voice_large._record_outbound_dial_result(
                    call_id=str(call_execution.id),
                    run_key="run-race",
                    client_provider="vapi",
                    provider_call_id="winner-call-1",
                    assistant_id="winner-asst",
                    phone_number="+16505550100",
                )
        finally:
            connections.close_all()
        return OutboundCallResult(
            success=True,
            assistant_id="loser-asst",
            phone_number_id="phone-1",
            phone_number="+16505550100",
        )

    setup_mock = MagicMock(side_effect=_setup_with_concurrent_writer)
    create_mock = MagicMock(return_value={"id": "should-never-dial"})
    vsm_factory, _ = _make_vsm_factory(
        setup_mock=setup_mock, create_outbound_mock=create_mock
    )
    activity_input = _outbound_input(str(call_execution.id), client_provider="vapi")

    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        side_effect=vsm_factory,
    ):
        if raced_state == "dialed":
            result = await _activity_env(workflow_run_id="run-race", attempt=2).run(
                voice_large.initiate_call, activity_input
            )
            assert result.success is True
            assert result.provider_call_id == "winner-call-1"
            assert result.provider_data["assistant_id"] == "winner-asst"
        else:
            with pytest.raises(RuntimeError, match="already in progress"):
                await _activity_env(workflow_run_id="run-race", attempt=2).run(
                    voice_large.initiate_call, activity_input
                )

    create_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Post-dial DB hiccup returns live call ID and keeps in-flight claim
# ---------------------------------------------------------------------------
@pytest.mark.django_db(transaction=True)
async def test_post_dial_record_failure_returns_live_call_and_keeps_claim(
    call_execution,
):
    setup_mock = MagicMock(
        return_value=OutboundCallResult(
            success=True,
            assistant_id="sim-asst-6",
            phone_number_id="phone-1",
            phone_number="+16505550100",
        )
    )
    create_mock = MagicMock(return_value={"id": "live-call-1"})
    vsm_factory, _ = _make_vsm_factory(
        setup_mock=setup_mock, create_outbound_mock=create_mock
    )
    activity_input = _outbound_input(str(call_execution.id), client_provider="bland")

    with (
        patch(
            "ee.voice.services.voice_service_manager.VoiceServiceManager",
            side_effect=vsm_factory,
        ),
        patch.object(
            voice_large,
            "_record_outbound_dial_result",
            side_effect=RuntimeError("transient db error"),
        ),
    ):
        output = await _activity_env(workflow_run_id="run-1", attempt=1).run(
            voice_large.initiate_call, activity_input
        )

    assert output.success is True
    assert output.provider_call_id == "live-call-1"
    stored = await _reload_call(call_execution.id)
    marker = stored.call_metadata[voice_large._OUTBOUND_DIAL_MARKER_KEY]
    assert marker["state"] == voice_large._DIAL_STATE_IN_FLIGHT


# ---------------------------------------------------------------------------
# Setup failure writes no marker; inbound calls are unaffected
# ---------------------------------------------------------------------------
@pytest.mark.django_db(transaction=True)
async def test_step1_setup_failure_leaves_no_marker_and_retry_succeeds(call_execution):
    setup_mock = MagicMock(
        side_effect=[
            OutboundCallResult(success=False, error="simulator busy"),
            OutboundCallResult(
                success=True,
                assistant_id="sim-asst-7",
                phone_number_id="phone-1",
                phone_number="+16505550100",
            ),
        ]
    )
    create_mock = MagicMock(return_value={"id": "after-setup-retry-1"})
    vsm_factory, _ = _make_vsm_factory(
        setup_mock=setup_mock, create_outbound_mock=create_mock
    )
    activity_input = _outbound_input(str(call_execution.id), client_provider="vapi")

    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        side_effect=vsm_factory,
    ):
        with pytest.raises(ValueError, match="Outbound call setup failed"):
            await _activity_env(workflow_run_id="run-1", attempt=1).run(
                voice_large.initiate_call, activity_input
            )

        after_fail = await _reload_call(call_execution.id)
        assert voice_large._OUTBOUND_DIAL_MARKER_KEY not in after_fail.call_metadata

        result = await _activity_env(workflow_run_id="run-1", attempt=2).run(
            voice_large.initiate_call, activity_input
        )

    assert result.success is True
    assert result.provider_call_id == "after-setup-retry-1"
    assert create_mock.call_count == 1


@pytest.mark.django_db(transaction=True)
async def test_inbound_call_path_does_not_write_outbound_marker(call_execution):
    inbound_mock = MagicMock(
        return_value=CallResult(
            success=True,
            provider_call_id="inbound-call-1",
            provider_data={"room_name": "room-1"},
        )
    )
    vsm_factory, _ = _make_vsm_factory(
        setup_mock=MagicMock(),
        create_outbound_mock=MagicMock(),
        inbound_mock=inbound_mock,
    )
    inbound_input = InitiateCallInput(
        call_id=str(call_execution.id),
        call_data={
            "call_id": str(call_execution.id),
            "call_type": "inbound",
            "customer_phone_number": "+18885550111",
        },
        system_prompt="You are a test caller.",
        voice_settings={"language": "en-US"},
        metadata={"workflow_id": "call-exec-inbound-1"},
        provider="livekit",
    )

    with patch(
        "ee.voice.services.voice_service_manager.VoiceServiceManager",
        side_effect=vsm_factory,
    ):
        output = await _activity_env(workflow_run_id="run-in-1", attempt=1).run(
            voice_large.initiate_call, inbound_input
        )

    assert output.success is True
    assert output.provider_call_id == "inbound-call-1"
    inbound_mock.assert_called_once()
    stored = await _reload_call(call_execution.id)
    assert voice_large._OUTBOUND_DIAL_MARKER_KEY not in stored.call_metadata

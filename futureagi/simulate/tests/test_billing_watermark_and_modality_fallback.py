"""Regression tests for atomic prompt-chat billed-tokens watermark and
hosted harness server-side fallback billing on call-action modality mismatch."""

from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.pydantic_schemas.chat import ChatRole, SimulationCallType
from simulate.services.chat_sim import _write_call_fields
from simulate.services.harness_usage import emit_harness_usage, usage_event_id
from simulate.services.test_executor import (
    TEXT_CALL_BILLED_TOKENS_KEY,
    advance_text_call_billed_watermark,
    emit_text_call_usage,
    get_text_call_billed_watermark,
    reset_text_call_billed_watermark,
    text_call_emission_scope,
    text_call_usage_event_id,
)
from simulate.tasks.chat_sim import _charge_unbilled_prompt_chat

pytestmark = pytest.mark.django_db


def _make_org_and_call(*, call_type: str = SimulationCallType.TEXT, duration: int = 0):
    org = Organization.objects.create(name=f"BillingOrg-{uuid4().hex[:8]}")
    ws = Workspace.objects.create(name=f"BillingWS-{uuid4().hex[:8]}", organization=org)
    run_test = RunTest.objects.create(
        name=f"Run-{uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
    )
    test_exec = TestExecution.objects.create(run_test=run_test)
    scenario = Scenarios.objects.create(
        name=f"Scenario-{uuid4().hex[:8]}",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=org,
        workspace=ws,
    )
    call = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario,
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=call_type,
        duration_seconds=duration,
        started_at=timezone.now(),
        call_metadata={},
    )
    return org, ws, call


def _add_chat_message(call: CallExecution, *, tokens: int, role: str = ChatRole.USER):
    return ChatMessageModel.objects.create(
        id=uuid4(),
        call_execution=call,
        role=role,
        messages="synthetic message",
        content={"text": "synthetic message"},
        organization=call.test_execution.run_test.organization,
        workspace=call.test_execution.run_test.workspace,
        session_id="session-1",
        tokens=tokens,
    )


class TestPromptChatBilledTokensWatermark:
    def test_concurrent_chargers_emit_once_and_later_retry_bills_only_delta(self):
        org, _ws, call = _make_org_and_call()
        _add_chat_message(call, tokens=60, role=ChatRole.USER)
        _add_chat_message(call, tokens=40, role=ChatRole.ASSISTANT)

        emitted: list = []
        with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
            # Simulate two concurrent chargers reading the same pre-update row
            # (both attempt to bill cumulative total=100 from W=0).
            first_won = emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=100,
                turns=1,
                outcome="completed",
            )
            stale_copy = CallExecution.objects.get(id=call.id)
            stale_copy.call_metadata = {}
            second_won = emit_text_call_usage(
                stale_copy,
                org_id=str(org.id),
                total_tokens=100,
                turns=1,
                outcome="failed",
            )

            assert first_won is True
            assert second_won is False
            assert len(emitted) == 1
            assert emitted[0].amount == 100
            assert emitted[0].event_id == text_call_usage_event_id(call, watermark=0)

            # A later retry appends 40 more tokens -> cumulative=140, delta=40.
            _add_chat_message(call, tokens=40, role=ChatRole.USER)
            retry_won = emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=140,
                turns=2,
                outcome="completed",
            )

        assert retry_won is True
        assert len(emitted) == 2
        assert emitted[1].amount == 40
        assert emitted[1].event_id == text_call_usage_event_id(call, watermark=100)
        assert emitted[0].event_id != emitted[1].event_id

        call.refresh_from_db()
        assert get_text_call_billed_watermark(call) == 140

    def test_concurrent_higher_total_charger_retries_cas_and_bills_remaining_delta(
        self,
    ):
        org, _ws, call = _make_org_and_call()
        _add_chat_message(call, tokens=100, role=ChatRole.USER)
        _add_chat_message(call, tokens=40, role=ChatRole.ASSISTANT)

        emitted: list = []
        original_update = CallExecution.objects.get_queryset().__class__.update
        interleaved = {"done": False}

        def interleaved_update(qs_self, **kwargs):
            # On Worker B's first CAS attempt (trying 0 -> 140), let Worker A
            # win 0 -> 100 first so Worker B's first CAS returns 0 and retries.
            if not interleaved["done"]:
                interleaved["done"] = True
                worker_a_won = emit_text_call_usage(
                    CallExecution.objects.get(id=call.id),
                    org_id=str(org.id),
                    total_tokens=100,
                    turns=1,
                    outcome="failed",
                )
                assert worker_a_won is True
            return original_update(qs_self, **kwargs)

        with (
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
            patch.object(
                CallExecution.objects.get_queryset().__class__,
                "update",
                interleaved_update,
            ),
        ):
            worker_b_won = emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=140,
                turns=2,
                outcome="completed",
            )

        assert worker_b_won is True
        assert len(emitted) == 2
        assert emitted[0].amount == 100
        assert emitted[0].event_id == text_call_usage_event_id(call, watermark=0)
        assert emitted[1].amount == 40
        assert emitted[1].event_id == text_call_usage_event_id(call, watermark=100)
        assert sum(e.amount for e in emitted) == 140
        call.refresh_from_db()
        assert get_text_call_billed_watermark(call) == 140

    def test_watermark_resets_only_when_messages_are_deleted(self):
        org, _ws, call = _make_org_and_call()
        _add_chat_message(call, tokens=80, role=ChatRole.USER)

        emitted: list = []
        with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
            assert emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=80,
                turns=1,
                outcome="completed",
            )
            # Rerun that keeps existing messages must NOT reset watermark or re-bill.
            assert reset_text_call_billed_watermark(call) is False
            call.refresh_from_db()
            assert get_text_call_billed_watermark(call) == 80
            assert (
                emit_text_call_usage(
                    call,
                    org_id=str(org.id),
                    total_tokens=80,
                    turns=1,
                    outcome="completed",
                )
                is False
            )
            assert len(emitted) == 1

            # Once counted messages are deleted, watermark may reset to 0.
            ChatMessageModel.objects.filter(call_execution=call).delete()
            assert reset_text_call_billed_watermark(call) is True
            call.refresh_from_db()
            assert get_text_call_billed_watermark(call) == 0

    def test_watermark_event_id_same_w_same_id_and_new_w_new_id(self):
        call_stub = SimpleNamespace(id=uuid4(), started_at=None)
        id_w0_a = text_call_usage_event_id(call_stub, watermark=0)
        id_w0_b = text_call_usage_event_id(call_stub, watermark=0)
        id_w50 = text_call_usage_event_id(call_stub, watermark=50)

        assert id_w0_a == id_w0_b
        assert id_w0_a != id_w50
        assert UUID(id_w0_a).version == 5
        assert UUID(id_w50).version == 5

    def test_store_failure_bills_once_and_zero_tokens_emit_no_event(self):
        org, _ws, call = _make_org_and_call()
        emitted: list = []

        with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
            # Zero tokens -> no event.
            with text_call_emission_scope() as scope:
                _charge_unbilled_prompt_chat(str(call.id), scope, outcome="failed")
            assert emitted == []

            # Simulate messages stored before a store failure at the end.
            _add_chat_message(call, tokens=55, role=ChatRole.USER)
            with text_call_emission_scope() as scope:
                _charge_unbilled_prompt_chat(str(call.id), scope, outcome="failed")
                _charge_unbilled_prompt_chat(str(call.id), scope, outcome="failed")

        assert len(emitted) == 1
        assert emitted[0].amount == 55
        assert emitted[0].event_id == text_call_usage_event_id(call, watermark=0)

    def test_initiate_chat_mid_chat_cannot_move_or_reset_watermark(self):
        _org, _ws, call = _make_org_and_call()
        claimed = advance_text_call_billed_watermark(call, 120)
        assert claimed == (0, 120)

        # Simulate a stale in-memory CallExecution snapshot loaded before
        # watermark advanced, then written by initiate_chat via _write_call_fields.
        stale = CallExecution.objects.get(id=call.id)
        stale.call_metadata = {"system_prompt": "keep-me"}
        _write_call_fields(
            stale,
            None,
            call_metadata={
                "chat_session_id": "sess-mid-chat",
                "chat_provider": "openai",
                TEXT_CALL_BILLED_TOKENS_KEY: 0,
            },
        )

        call.refresh_from_db()
        assert get_text_call_billed_watermark(call) == 120
        assert call.call_metadata["chat_session_id"] == "sess-mid-chat"
        assert call.call_metadata["chat_provider"] == "openai"


def _make_hosted_harness_attempt(
    *,
    org: Organization,
    ws: Workspace,
    call: CallExecution,
    modality: str,
    scenario_key: str = "scn-1",
):
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.RUNNING,
        current_stage="running",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={
            "metadata": {"modality": modality},
            "runtime": {"max_duration_seconds": 600},
        },
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
        state=HostedHarnessAttempt.State.RUNNING,
    )
    scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key=scenario_key,
        call_execution=call,
    )
    execution = HostedHarnessExecution.objects.create(
        job=job,
        source_scenario=scenario,
        execution_key=scenario_key,
        trial_index=0,
        call_execution=call,
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt=attempt,
        scenario=scenario,
        execution=execution,
        attempt_number=1,
        digest=f"sha256:{uuid4().hex}",
        status="passed",
        body={"call": {"id": str(call.id)}},
    )
    return attempt


class TestHostedHarnessModalityMismatchServerFallback:
    def test_mismatched_voice_call_billed_in_minutes_from_recorded_duration(
        self, caplog
    ):
        org, ws, call = _make_org_and_call(
            call_type=SimulationCallType.VOICE, duration=90
        )
        attempt = _make_hosted_harness_attempt(
            org=org, ws=ws, call=call, modality="voice", scenario_key="voice-scn-1"
        )
        report = {
            "records": [
                {
                    "id": "rec-voice-mismatch",
                    "action": "text_call",
                    "amount": 999,
                    "scenario_key": "voice-scn-1",
                    "occurred_at": timezone.now().isoformat(),
                    "funding": "platform",
                    "outcome": "completed",
                }
            ]
        }

        emitted: list = []
        with (
            caplog.at_level(logging.WARNING),
            patch("simulate.services.harness_usage.is_oss", return_value=False),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            emit_harness_usage(attempt, report)

        assert len(emitted) == 1
        event = emitted[0]
        assert event.event_type == "voice_call"
        assert event.amount == pytest.approx(1.5)
        assert event.properties["unit"] == "minutes"
        assert event.properties["measured_by"] == "server_fallback"
        assert event.properties["reported_action"] == "text_call"
        assert any("harness_usage_action_mismatch" in r.message for r in caplog.records)

    def test_mismatched_text_call_billed_in_tokens_from_stored_messages(self, caplog):
        org, ws, call = _make_org_and_call(call_type=SimulationCallType.TEXT)
        _add_chat_message(call, tokens=125, role=ChatRole.USER)
        _add_chat_message(call, tokens=150, role=ChatRole.ASSISTANT)
        attempt = _make_hosted_harness_attempt(
            org=org, ws=ws, call=call, modality="text", scenario_key="text-scn-1"
        )
        report = {
            "records": [
                {
                    "id": "rec-text-mismatch",
                    "action": "voice_call",
                    "amount": 3.5,
                    "scenario_key": "text-scn-1",
                    "occurred_at": timezone.now().isoformat(),
                    "funding": "platform",
                    "outcome": "completed",
                }
            ]
        }

        emitted: list = []
        with (
            caplog.at_level(logging.WARNING),
            patch("simulate.services.harness_usage.is_oss", return_value=False),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            emit_harness_usage(attempt, report)

        assert len(emitted) == 1
        event = emitted[0]
        assert event.event_type == "text_call"
        assert event.amount == 275
        assert event.properties["unit"] == "tokens"
        assert event.properties["measured_by"] == "server_fallback"
        assert event.properties["reported_action"] == "voice_call"
        assert any("harness_usage_action_mismatch" in r.message for r in caplog.records)

    def test_mismatched_call_never_billed_twice(self):
        org, ws, call = _make_org_and_call(
            call_type=SimulationCallType.VOICE, duration=120
        )
        attempt = _make_hosted_harness_attempt(
            org=org, ws=ws, call=call, modality="voice", scenario_key="voice-scn-2"
        )
        report = {
            "records": [
                {
                    "id": "rec-dedup-1",
                    "action": "text_call",
                    "amount": 400,
                    "scenario_key": "voice-scn-2",
                    "occurred_at": timezone.now().isoformat(),
                    "funding": "platform",
                    "outcome": "completed",
                }
            ]
        }

        emitted: list = []
        with (
            patch("simulate.services.harness_usage.is_oss", return_value=False),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            emit_harness_usage(attempt, report)
            emit_harness_usage(attempt, report)

        expected_id = str(usage_event_id(attempt.id, "rec-dedup-1"))
        assert len(emitted) == 2
        assert {e.event_id for e in emitted} == {expected_id}
        assert all(
            e.event_type == "voice_call" and e.amount == pytest.approx(2.0)
            for e in emitted
        )

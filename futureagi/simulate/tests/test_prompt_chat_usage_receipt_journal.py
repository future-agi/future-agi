"""Regression tests for durable prompt-chat usage receipt journaling and replay."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models import CallExecution, RunTest, Scenarios, TestExecution
from simulate.models.chat_message import ChatMessageModel
from simulate.pydantic_schemas.chat import ChatRole, SimulationCallType
from simulate.services.alk_simulate_ingestion import is_reserved_call_metadata_key
from simulate.services.test_executor import (
    TEXT_CALL_BILLED_TOKENS_KEY,
    TEXT_CALL_USAGE_RECEIPTS_KEY,
    emit_text_call_usage,
    get_text_call_billed_watermark,
    get_text_call_usage_receipts,
    merge_call_metadata_preserving_watermark,
    replay_pending_text_call_usage_receipts,
    text_call_usage_event_id,
)

pytestmark = pytest.mark.django_db


def _make_org_and_call():
    org = Organization.objects.create(name=f"ReceiptOrg-{uuid4().hex[:8]}")
    ws = Workspace.objects.create(name=f"ReceiptWS-{uuid4().hex[:8]}", organization=org)
    run_test = RunTest.objects.create(
        name=f"ReceiptRun-{uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
    )
    test_exec = TestExecution.objects.create(run_test=run_test)
    scenario = Scenarios.objects.create(
        name=f"ReceiptScenario-{uuid4().hex[:8]}",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=org,
        workspace=ws,
    )
    call = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario,
        status=CallExecution.CallStatus.ONGOING,
        simulation_call_type=SimulationCallType.TEXT,
        duration_seconds=0,
        started_at=timezone.now(),
        call_metadata={},
    )
    return org, call


def _add_chat_message(call: CallExecution, *, tokens: int, role: str = ChatRole.USER):
    return ChatMessageModel.objects.create(
        id=uuid4(),
        call_execution=call,
        role=role,
        messages="synthetic message",
        content={"text": "synthetic message"},
        organization=call.test_execution.run_test.organization,
        workspace=call.test_execution.run_test.workspace,
        session_id="receipt-session-1",
        tokens=tokens,
    )


class TestPromptChatUsageReceiptJournal:
    def test_successful_emit_journals_confirmed_receipt(self):
        org, call = _make_org_and_call()
        _add_chat_message(call, tokens=120)

        emitted: list = []
        with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
            ok = emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=120,
                turns=2,
                outcome="completed",
            )

        assert ok is True
        assert len(emitted) == 1
        assert emitted[0].properties["workspace_id"] == str(
            call.test_execution.run_test.workspace_id
        )
        call.refresh_from_db()
        assert get_text_call_billed_watermark(call) == 120
        receipts = get_text_call_usage_receipts(call)
        assert len(receipts) == 1
        assert receipts[0]["event_id"] == text_call_usage_event_id(call, watermark=0)
        assert receipts[0]["watermark_from"] == 0
        assert receipts[0]["watermark_to"] == 120
        assert receipts[0]["amount"] == 120
        assert receipts[0]["turns"] == 2
        assert receipts[0]["outcome"] == "completed"
        assert receipts[0]["status"] == "emitted"
        assert receipts[0].get("created_at")
        assert receipts[0].get("emitted_at")

    def test_failed_emit_persists_pending_receipt_and_retry_replays_exact_event_id(
        self,
    ):
        org, call = _make_org_and_call()
        _add_chat_message(call, tokens=90)

        with (
            patch(
                "ee.usage.services.emitter.emit",
                side_effect=RuntimeError("billing transport unavailable"),
            ),
            pytest.raises(RuntimeError, match="billing transport unavailable"),
        ):
            emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=90,
                turns=1,
                outcome="failed",
            )

        call.refresh_from_db()
        assert get_text_call_billed_watermark(call) == 90
        pending = get_text_call_usage_receipts(call)
        assert len(pending) == 1
        assert pending[0]["status"] == "pending"
        assert pending[0]["amount"] == 90
        assert pending[0]["event_id"] == text_call_usage_event_id(call, watermark=0)
        assert "emitted_at" not in pending[0]

        # A retry with the same cumulative total must still replay the pending
        # receipt with the exact deterministic event_id, then stop re-emitting.
        emitted: list = []
        with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
            replayed_ok = emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=90,
                turns=1,
                outcome="failed",
            )
            repeat_ok = emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=90,
                turns=1,
                outcome="failed",
            )

        assert replayed_ok is True
        assert repeat_ok is False
        assert len(emitted) == 1
        assert emitted[0].event_id == text_call_usage_event_id(call, watermark=0)
        assert emitted[0].amount == 90

        call.refresh_from_db()
        confirmed = get_text_call_usage_receipts(call)
        assert len(confirmed) == 1
        assert confirmed[0]["status"] == "emitted"
        assert confirmed[0].get("emitted_at")

    def test_retry_after_failed_emit_and_more_tokens_replays_pending_then_bills_delta(
        self,
    ):
        org, call = _make_org_and_call()
        _add_chat_message(call, tokens=100)

        with (
            patch(
                "ee.usage.services.emitter.emit",
                side_effect=RuntimeError("broker timeout"),
            ),
            pytest.raises(RuntimeError, match="broker timeout"),
        ):
            emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=100,
                turns=1,
                outcome="failed",
            )

        _add_chat_message(call, tokens=45)
        emitted: list = []
        with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
            ok = emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=145,
                turns=2,
                outcome="completed",
            )

        assert ok is True
        assert len(emitted) == 2
        assert emitted[0].event_id == text_call_usage_event_id(call, watermark=0)
        assert emitted[0].amount == 100
        assert emitted[1].event_id == text_call_usage_event_id(call, watermark=100)
        assert emitted[1].amount == 45

        call.refresh_from_db()
        receipts = get_text_call_usage_receipts(call)
        assert len(receipts) == 2
        assert [r["status"] for r in receipts] == ["emitted", "emitted"]
        assert [r["amount"] for r in receipts] == [100, 45]
        assert get_text_call_billed_watermark(call) == 145

    def test_explicit_replay_helper_recovers_pending_receipts_once(self):
        org, call = _make_org_and_call()
        with (
            patch("ee.usage.services.emitter.emit", side_effect=RuntimeError("down")),
            pytest.raises(RuntimeError, match="down"),
        ):
            emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=60,
                turns=1,
                outcome="failed",
            )

        emitted: list = []
        with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
            first = replay_pending_text_call_usage_receipts(call, org_id=str(org.id))
            second = replay_pending_text_call_usage_receipts(call, org_id=str(org.id))

        assert first == 1
        assert second == 0
        assert len(emitted) == 1
        assert emitted[0].amount == 60

    def test_metadata_merge_and_ingestion_reserve_receipt_journal_key(self):
        org, call = _make_org_and_call()
        with patch("ee.usage.services.emitter.emit"):
            assert (
                emit_text_call_usage(
                    call,
                    org_id=str(org.id),
                    total_tokens=75,
                    turns=1,
                    outcome="completed",
                )
                is True
            )

        merge_call_metadata_preserving_watermark(
            call,
            {
                "chat_session_id": "sess-preserve-receipts",
                TEXT_CALL_BILLED_TOKENS_KEY: 0,
                TEXT_CALL_USAGE_RECEIPTS_KEY: [],
            },
        )
        call.refresh_from_db()
        assert call.call_metadata["chat_session_id"] == "sess-preserve-receipts"
        assert get_text_call_billed_watermark(call) == 75
        assert len(get_text_call_usage_receipts(call)) == 1
        assert is_reserved_call_metadata_key(TEXT_CALL_BILLED_TOKENS_KEY) is True
        assert is_reserved_call_metadata_key(TEXT_CALL_USAGE_RECEIPTS_KEY) is True

    def test_replayed_receipt_and_unreadable_run_workspace_behavior(self):
        org, call = _make_org_and_call()
        _add_chat_message(call, tokens=60)
        with (
            patch(
                "ee.usage.services.emitter.emit",
                side_effect=RuntimeError("transport down"),
            ),
            pytest.raises(RuntimeError),
        ):
            emit_text_call_usage(
                call,
                org_id=str(org.id),
                total_tokens=60,
                turns=1,
                outcome="failed",
            )

        replayed: list = []
        with patch("ee.usage.services.emitter.emit", side_effect=replayed.append):
            count = replay_pending_text_call_usage_receipts(call, org_id=str(org.id))

        assert count == 1
        assert len(replayed) == 1
        assert replayed[0].properties["workspace_id"] == str(
            call.test_execution.run_test.workspace_id
        )

        # A call whose run_test relation raises still emits with "".
        class _BrokenCall:
            id = call.id

            @property
            def test_execution(self):
                raise RuntimeError("relation unavailable")

        fallback: list = []
        with (
            patch("ee.usage.services.emitter.emit", side_effect=fallback.append),
            patch(
                "simulate.services.test_executor.advance_text_call_billed_watermark",
                return_value=(0, 30),
            ),
        ):
            ok = emit_text_call_usage(
                _BrokenCall(),
                org_id=str(org.id),
                total_tokens=30,
                turns=1,
                outcome="completed",
            )
        assert ok is True
        assert len(fallback) == 1
        assert fallback[0].properties["workspace_id"] == ""

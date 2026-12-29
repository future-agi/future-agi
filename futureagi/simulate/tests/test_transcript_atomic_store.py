"""The transcript delete-and-recreate runs in one transaction.

The transaction layer is replaced with a recorder, so the tests check where
each step runs (inside the outer block, inside a per-row savepoint, or after
the block) without a database.
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from simulate.models import CallTranscript
from simulate.services import test_executor as executor_module


class _Recorder:
    def __init__(self):
        self.depth = 0
        self.events = []

    @contextlib.contextmanager
    def atomic(self):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1


@pytest.fixture
def recorder(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(
        "simulate.services.test_executor.transaction",
        SimpleNamespace(atomic=rec.atomic),
    )

    call_execution = SimpleNamespace(
        id="call-1",
        service_provider_call_id="provider-1",
        call_metadata={"call_direction": "inbound"},
        analysis_data=None,
        save=lambda **_kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.test_executor.CallExecution",
        SimpleNamespace(objects=SimpleNamespace(get=lambda **_kw: call_execution)),
    )

    def delete():
        rec.events.append(("delete", rec.depth))

    fail_on = {"content": None}

    def create(**kwargs):
        rec.events.append(("enter", rec.depth, kwargs["content"]))
        if kwargs["content"] == fail_on["content"]:
            raise RuntimeError("row failed")
        rec.events.append(("create", rec.depth, kwargs["content"]))

    def log_error(*_args, **_kwargs):
        rec.events.append(("error", rec.depth))

    monkeypatch.setattr(executor_module.logger, "error", log_error)

    monkeypatch.setattr(
        "simulate.services.test_executor.CallTranscript",
        SimpleNamespace(
            SpeakerRole=CallTranscript.SpeakerRole,
            all_objects=SimpleNamespace(
                filter=lambda **_kw: SimpleNamespace(delete=delete)
            ),
            objects=SimpleNamespace(create=create),
        ),
    )

    def analyze(_call):
        rec.events.append(("analyze", rec.depth))
        return SimpleNamespace(
            new_nodes=[],
            new_edges=[],
            current_path=[],
            expected_path=[],
            analysis_summary="",
        )

    monkeypatch.setattr(
        "simulate.services.test_executor.BranchDeviationAnalyzer",
        lambda: SimpleNamespace(
            analyze_call_execution_branch=analyze,
            input_fingerprint_for_call=lambda _call: None,
        ),
    )

    items = [
        {"speaker_role": "user", "content": "one"},
        {"speaker_role": "bot", "content": "two"},
        {"speaker_role": "bot", "content": "three"},
    ]
    voice = MagicMock()
    voice.get_call.return_value.transcript = {
        "vapi": {"transcripts": items},
    }
    executor = executor_module.TestExecutor.__new__(executor_module.TestExecutor)
    executor.voice_service_manager = voice
    executor.system_voice_provider = "vapi"
    rec.executor = executor
    rec.fail_on = fail_on
    return rec


class TestTranscriptAtomicStore:
    def test_delete_and_creates_run_in_one_transaction(self, recorder):
        recorder.executor._fetch_and_store_transcript("call-1")

        assert recorder.events[0] == ("delete", 1)
        creates = [e for e in recorder.events if e[0] == "create"]
        assert [e[2] for e in creates] == ["one", "two", "three"]
        # Outer transaction plus one savepoint per row.
        assert all(e[1] == 2 for e in creates)

    def test_analysis_runs_after_the_transaction_closes(self, recorder):
        recorder.executor._fetch_and_store_transcript("call-1")

        # The rewrite ran inside the transaction before the analysis, which
        # runs once it has closed.
        before = recorder.events[: recorder.events.index(("analyze", 0))]
        assert ("delete", 1) in before
        assert [e[1] for e in before if e[0] == "create"] == [2, 2, 2]
        assert recorder.events[-1] == ("analyze", 0)

    def test_failed_row_is_isolated_in_its_savepoint(self, recorder):
        recorder.fail_on["content"] = "two"

        recorder.executor._fetch_and_store_transcript("call-1")

        created = [e[2] for e in recorder.events if e[0] == "create"]
        assert created == ["one", "three"]
        # The failing row ran inside its own savepoint (depth 2), and its error
        # was handled back in the still-open outer transaction (depth 1).
        failing = recorder.events.index(("enter", 2, "two"))
        assert recorder.events[failing + 1] == ("error", 1)
        assert ("create", 2, "three") in recorder.events[failing + 2 :]
        assert recorder.events[-1] == ("analyze", 0)


class TestStoreCompleteCallDataStatusOrder:
    @staticmethod
    def _build_call_data(
        *, status: str = "completed", duration_seconds: int = 15, costs=None
    ):
        return SimpleNamespace(
            status=status,
            assistant_id="asst-1",
            customer_phone_number="+15550001111",
            call_type="inboundPhoneCall",
            started_at=None,
            ended_at=None,
            recording_available=False,
            recording_url=None,
            raw_log={"vapi": {}},
            summary="summary",
            ended_reason="assistant-ended-call",
            cost=sum((costs or {}).values()),
            cost_breakdown={"vapi": costs} if costs else {},
            analysis_data={},
            transcript=None,
            transcript_available=True,
            duration_seconds=duration_seconds,
            metadata={},
        )

    @staticmethod
    def _build_call_execution(events: list, persisted: dict):
        call_execution = SimpleNamespace(
            id="call-1",
            service_provider_call_id="provider-1",
            call_metadata={"call_direction": "inbound"},
            provider_call_data={},
            analysis_data={},
            status="ongoing",
            transcript_available=False,
            duration_seconds=0,
            recording_url=None,
            started_at=None,
            completed_at=None,
            agent_version=None,
            test_execution=SimpleNamespace(agent_definition=None),
            refresh_from_db=lambda: None,
        )

        def save(update_fields=None):
            fields = list(update_fields or [])
            events.append(("save", fields, call_execution.status))
            for field in fields:
                persisted[field] = getattr(call_execution, field, None)

        call_execution.save = save
        return call_execution

    def _run_store(
        self, monkeypatch, *, duration_seconds=15, transcript_error=None, costs=None
    ):
        events: list = []
        persisted = {"status": "ongoing", "transcript_available": False}
        call_execution = self._build_call_execution(events, persisted)

        monkeypatch.setattr(
            "simulate.services.test_executor.close_old_connections",
            lambda: None,
        )
        monkeypatch.setattr(
            "simulate.services.test_executor.CallExecution",
            SimpleNamespace(
                CallStatus=executor_module.CallExecution.CallStatus,
                objects=SimpleNamespace(get=lambda **_kw: call_execution),
            ),
        )

        voice = MagicMock()
        voice.get_call.return_value = self._build_call_data(
            status=executor_module.CallExecution.CallStatus.COMPLETED,
            duration_seconds=duration_seconds,
            costs=costs,
        )

        executor = executor_module.TestExecutor.__new__(executor_module.TestExecutor)
        executor.voice_service_manager = voice
        executor.system_voice_provider = executor_module.ProviderChoices.VAPI

        seen_during_transcript = {}

        def fake_fetch_and_store(call_id):
            seen_during_transcript["status"] = persisted["status"]
            seen_during_transcript["transcript_available"] = persisted[
                "transcript_available"
            ]
            events.append(("transcript", call_id))
            if transcript_error is not None:
                raise transcript_error

        monkeypatch.setattr(
            executor, "_fetch_and_store_transcript", fake_fetch_and_store
        )
        executor._store_complete_call_data("call-1")
        return events, persisted, seen_during_transcript

    def test_status_is_saved_only_after_transcript_is_written(self, monkeypatch):
        events, persisted, seen = self._run_store(monkeypatch)

        # While the transcript is being fetched and rewritten, the terminal
        # status and transcript_available flag have not yet been persisted.
        assert seen == {"status": "ongoing", "transcript_available": False}

        transcript_idx = events.index(("transcript", "call-1"))
        saves_before = [e for e in events[:transcript_idx] if e[0] == "save"]
        saves_after = [e for e in events[transcript_idx + 1 :] if e[0] == "save"]

        assert saves_before
        assert all("status" not in e[1] for e in saves_before)
        assert all("transcript_available" not in e[1] for e in saves_before)

        assert saves_after == [
            (
                "save",
                ["status", "transcript_available"],
                executor_module.CallExecution.CallStatus.COMPLETED,
            )
        ]
        assert persisted["status"] == executor_module.CallExecution.CallStatus.COMPLETED
        assert persisted["transcript_available"] is True

    def test_status_is_still_saved_if_transcript_fetch_raises(self, monkeypatch):
        events, persisted, seen = self._run_store(
            monkeypatch, transcript_error=RuntimeError("provider timeout")
        )

        assert seen == {"status": "ongoing", "transcript_available": False}
        assert persisted["status"] == executor_module.CallExecution.CallStatus.COMPLETED
        assert persisted["transcript_available"] is True
        assert events[-1] == (
            "save",
            ["status", "transcript_available"],
            executor_module.CallExecution.CallStatus.COMPLETED,
        )

    def test_zero_duration_failed_status_is_saved_after_transcript(self, monkeypatch):
        events, persisted, seen = self._run_store(monkeypatch, duration_seconds=0)

        assert seen == {"status": "ongoing", "transcript_available": False}
        assert persisted["status"] == executor_module.CallExecution.CallStatus.FAILED
        assert events[-1] == (
            "save",
            ["status", "transcript_available"],
            executor_module.CallExecution.CallStatus.FAILED,
        )

    def test_the_stored_model_cost_is_exact(self, monkeypatch):
        from decimal import Decimal

        from simulate.services.voice_billing import native_voice_call_provider_cost_usd

        _, persisted, _ = self._run_store(
            monkeypatch,
            costs={"stt": 0.006, "llm": 0.015, "tts": 0.015, "vapi": 0.05},
        )

        # Without the telephone line, and not cut to whole cents.
        stored = SimpleNamespace(**{**persisted, "duration_seconds": 15})
        assert native_voice_call_provider_cost_usd(stored) == Decimal("0.036")

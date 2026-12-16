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

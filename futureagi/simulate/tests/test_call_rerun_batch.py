"""Unit tests for batched call rerun snapshotting and reset."""

from __future__ import annotations

import ast
import contextlib
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from simulate.services import call_rerun


class _FakeCall:
    def __init__(self, call_id=None, *, metadata=None, status="failed"):
        self.id = call_id or uuid.uuid4()
        self.pk = self.id
        self.call_metadata = dict(metadata) if metadata is not None else {}
        self.status = status
        self.service_provider_call_id = "prov-1"
        self.started_at = None
        self.completed_at = None
        self.ended_at = None
        self.duration_seconds = 12
        self.recording_url = None
        self.stereo_recording_url = None
        self.cost_cents = 5
        self.customer_cost_cents = 5
        self.customer_cost_breakdown = None
        self.stt_cost_cents = None
        self.llm_cost_cents = None
        self.tts_cost_cents = None
        self.vapi_cost_cents = None
        self.call_summary = "summary"
        self.ended_reason = "error"
        self.overall_score = None
        self.response_time_ms = 120
        self.assistant_id = None
        self.customer_number = None
        self.call_type = None
        self.analysis_data = None
        self.evaluation_data = None
        self.message_count = 2
        self.transcript_available = True
        self.recording_available = False
        self.eval_outputs = {"metric": {"score": 0.0}}
        self.tool_outputs = {}
        self.provider_call_data = {"ok": False}
        self.monitor_call_data = None
        self.avg_agent_latency_ms = None
        self.user_interruption_count = None
        self.user_interruption_rate = None
        self.user_wpm = None
        self.bot_wpm = None
        self.talk_ratio = None
        self.ai_interruption_count = None
        self.ai_interruption_rate = None
        self.avg_stop_time_after_interruption_ms = None
        self.conversation_metrics_data = None
        self.updated_at = None
        self.reset_called_with_save = None

    def reset_to_default(self, save: bool = True):
        self.reset_called_with_save = save
        self.status = "pending"
        self.eval_outputs = {}
        self.tool_outputs = {}
        self.transcript_available = False
        self.recording_available = False


class _FakeSnapshot:
    class RerunType:
        CALL_AND_EVAL = "call_and_eval"

    def __init__(self, **kwargs):
        self.id = uuid.uuid4()
        for key, value in kwargs.items():
            setattr(self, key, value)


def _run_batched_clear(
    calls,
    *,
    batch_size=500,
    transcript_rows=None,
    chat_rows=None,
    keep_metadata_keys=("row_id", "execution_key"),
):
    counts = {
        "select_for_update": 0,
        "chat_fetch": 0,
        "transcript_fetch": 0,
        "bulk_create": 0,
        "transcript_delete": 0,
        "chat_delete": 0,
        "sdk_send_delete": 0,
        "retire_investigations": 0,
        "hide_logs": 0,
        "bulk_update": 0,
    }
    recorded = {
        "lock_chunks": [],
        "delete_chunks": [],
        "chat_delete_chunks": [],
        "transcript_fetch_ids": [],
        "bulk_create_batch_sizes": [],
        "bulk_update_batch_sizes": [],
        "bulk_update_fields": [],
        "created_snapshots": [],
    }
    transcript_rows = list(transcript_rows or [])
    chat_rows = dict(chat_rows or {})
    locked_map = {c.id: dict(c.call_metadata) for c in calls}

    class _LockQS:
        def filter(self, *, pk__in):
            counts["select_for_update"] += 1
            recorded["lock_chunks"].append(list(pk__in))
            self._ids = list(pk__in)
            return self

        def order_by(self, *args):
            return self

        def values_list(self, *args):
            return [(cid, locked_map[cid]) for cid in self._ids]

    class _CallExecManager:
        def select_for_update(self):
            return _LockQS()

        def bulk_update(self, objs, fields, batch_size=None):
            counts["bulk_update"] += 1
            recorded["bulk_update_batch_sizes"].append(batch_size)
            recorded["bulk_update_fields"].append(list(fields))

    class _FakeCallExecutionModel:
        RESET_FIELDS = ["status", "eval_outputs", "status"]
        objects = _CallExecManager()

    class _TranscriptQS:
        def __init__(self, chunk_ids):
            self._ids = set(chunk_ids)

        def values(self, *args):
            counts["transcript_fetch"] += 1
            recorded["transcript_fetch_ids"].append(set(self._ids))
            return [
                dict(row)
                for row in transcript_rows
                if row["call_execution_id"] in self._ids
            ]

        def delete(self):
            counts["transcript_delete"] += 1
            recorded["delete_chunks"].append(len(self._ids))
            return (0, {})

    class _FakeTranscriptModel:
        class objects:
            @staticmethod
            def filter(*, call_execution_id__in):
                return _TranscriptQS(call_execution_id__in)

    class _FakeChatMessageModel:
        class objects:
            @staticmethod
            def filter(*, call_execution_id__in):
                ids = list(call_execution_id__in)

                class _DelQS:
                    def delete(self):
                        counts["chat_delete"] += 1
                        recorded["chat_delete_chunks"].append(ids)
                        return (0, {})

                return _DelQS()

    def _chat_by_call(chunk_ids):
        counts["chat_fetch"] += 1
        return {
            cid: [dict(row) for row in chat_rows.get(cid, [])] for cid in chunk_ids
        }

    class _FakeSDKSendModel:
        class objects:
            @staticmethod
            def filter(*, call_execution_id__in):
                class _DelQS:
                    def delete(self):
                        counts["sdk_send_delete"] += 1
                        return (0, {})

                return _DelQS()

    class _FakeSnapshotManager:
        @staticmethod
        def bulk_create(objs, batch_size=None):
            counts["bulk_create"] += 1
            recorded["bulk_create_batch_sizes"].append(batch_size)
            recorded["created_snapshots"].extend(objs)
            return objs

    _FakeSnapshot.objects = _FakeSnapshotManager

    def _retire(chunk_ids):
        counts["retire_investigations"] += 1
        return len(list(chunk_ids))

    def _hide(chunk_ids):
        counts["hide_logs"] += 1
        return len(list(chunk_ids))

    fake_inv_module = SimpleNamespace(retire_call_investigations=_retire)

    with (
        patch.object(call_rerun.transaction, "atomic", contextlib.nullcontext),
        patch.object(call_rerun, "CallExecution", _FakeCallExecutionModel),
        patch.object(call_rerun, "CallExecutionSnapshot", _FakeSnapshot),
        patch.object(call_rerun, "CallTranscript", _FakeTranscriptModel),
        patch.object(call_rerun, "SDKPromptChatSend", _FakeSDKSendModel),
        patch.object(call_rerun, "ChatMessageModel", _FakeChatMessageModel),
        patch.object(call_rerun, "with_speakers", lambda qs: qs),
        patch.object(call_rerun, "hide_earlier_call_logs", _hide),
        patch.object(call_rerun, "timed_messages_by_call", _chat_by_call),
        patch.object(call_rerun, "attempt_end", lambda _c: {"status": "failed"}),
        patch.object(
            call_rerun,
            "_strip_recordings_if_needed",
            lambda _c, _m=None: (False, frozenset()),
        ),
        patch.dict(
            "sys.modules",
            {"tracer.services.simulation_investigation": fake_inv_module},
        ),
    ):
        snapshots = call_rerun.clear_calls_for_rerun(
            calls,
            keep_metadata_keys=keep_metadata_keys,
            batch_size=batch_size,
        )

    return snapshots, counts, recorded


def test_clear_calls_for_rerun_batches_operations_independent_of_call_count():
    small_calls = [_FakeCall(metadata={"execution_key": f"k-{i}"}) for i in range(3)]
    large_calls = [_FakeCall(metadata={"execution_key": f"k-{i}"}) for i in range(25)]

    _, small_counts, _ = _run_batched_clear(small_calls, batch_size=500)
    _, large_counts, _ = _run_batched_clear(large_calls, batch_size=500)

    expected_constant = {
        "select_for_update": 1,
        "chat_fetch": 1,
        "transcript_fetch": 1,
        "bulk_create": 1,
        "transcript_delete": 1,
        "chat_delete": 1,
        "sdk_send_delete": 1,
        "retire_investigations": 1,
        "hide_logs": 1,
        "bulk_update": 1,
    }
    assert small_counts == expected_constant
    assert large_counts == expected_constant


def test_clear_calls_for_rerun_chunks_large_batches_by_batch_size():
    ordered_ids = sorted(uuid.uuid4() for _ in range(5))
    unsorted_ids = [
        ordered_ids[4],
        ordered_ids[1],
        ordered_ids[3],
        ordered_ids[0],
        ordered_ids[2],
    ]
    calls = [
        _FakeCall(call_id=cid, metadata={"execution_key": f"k-{i}"})
        for i, cid in enumerate(unsorted_ids)
    ]

    snapshots, counts, recorded = _run_batched_clear(calls, batch_size=2)

    assert len(snapshots) == 5
    assert [len(chunk) for chunk in recorded["lock_chunks"]] == [2, 2, 1]
    flattened_locks = [cid for chunk in recorded["lock_chunks"] for cid in chunk]
    assert flattened_locks == ordered_ids
    assert recorded["delete_chunks"] == [2, 2, 1]
    assert [len(chunk) for chunk in recorded["chat_delete_chunks"]] == [2, 2, 1]
    assert counts["select_for_update"] == 3
    assert counts["chat_fetch"] == 3
    assert counts["transcript_delete"] == 3
    assert counts["chat_delete"] == 3
    assert counts["sdk_send_delete"] == 3
    assert counts["retire_investigations"] == 3
    assert counts["hide_logs"] == 3
    assert recorded["bulk_create_batch_sizes"] == [2]
    assert recorded["bulk_update_batch_sizes"] == [2]


def test_clear_calls_for_rerun_snapshots_and_resets_match_single_call_parity():
    c1 = _FakeCall(
        metadata={"execution_key": "ex-1", "row_id": "row-1", "ephemeral": "drop"}
    )
    c2 = _FakeCall(
        metadata={"execution_key": "ex-2", "row_id": "row-2", "ephemeral": "drop"}
    )
    rows = [
        {
            "call_execution_id": c1.id,
            "speaker_role": "user",
            "content": "hello",
            "start_time_ms": 0,
            "end_time_ms": 100,
            "confidence_score": 0.99,
            "speaker_name": "",
            "actor_id": None,
        }
    ]

    snapshots, _, recorded = _run_batched_clear(
        [c1, c2],
        transcript_rows=rows,
        keep_metadata_keys=("execution_key",),
    )

    assert len(snapshots) == 2
    assert snapshots[0].transcripts == [
        {
            "speaker_role": "user",
            "content": "hello",
            "start_time_ms": 0,
            "end_time_ms": 100,
            "confidence_score": 0.99,
            "speaker_name": "",
            "actor_id": None,
        }
    ]
    assert snapshots[1].transcripts == []

    for call, snap in zip([c1, c2], snapshots, strict=True):
        assert call.reset_called_with_save is False
        assert call.status == "pending"
        assert call.updated_at is not None
        assert "ephemeral" not in call.call_metadata
        assert call.call_metadata["execution_key"].startswith("ex-")
        assert call.call_metadata["row_id"].startswith("row-")
        assert str(snap.id) in call.call_metadata[call_rerun.ATTEMPTS_KEY]

    fields = recorded["bulk_update_fields"][0]
    assert len(fields) == len(set(fields))
    assert set(fields) == {"status", "eval_outputs", "call_metadata", "updated_at"}


def test_clear_calls_for_rerun_snapshots_chat_turns_and_deletes_chat_messages():
    chat_call = _FakeCall(metadata={"execution_key": "ex-chat"})
    voice_call = _FakeCall(metadata={"execution_key": "ex-voice"})
    chat_turns = [
        {"speaker_role": "user", "content": "hi", "start_time_ms": 0},
        {"speaker_role": "assistant", "content": "hello", "start_time_ms": 400},
    ]
    voice_row = {
        "call_execution_id": voice_call.id,
        "speaker_role": "user",
        "content": "spoken",
        "start_time_ms": 0,
        "end_time_ms": 50,
        "confidence_score": 0.9,
        "speaker_name": "",
        "actor_id": None,
    }

    snapshots, counts, recorded = _run_batched_clear(
        [chat_call, voice_call],
        transcript_rows=[voice_row],
        chat_rows={chat_call.id: chat_turns},
    )

    by_call = {snap.call_execution.id: snap for snap in snapshots}
    assert by_call[chat_call.id].transcripts == chat_turns
    assert by_call[voice_call.id].transcripts == [
        {k: v for k, v in voice_row.items() if k != "call_execution_id"}
    ]
    # Chat turns come from one batched read; only the call without them reads stored transcripts.
    assert counts["chat_fetch"] == 1
    assert recorded["transcript_fetch_ids"] == [{voice_call.id}]
    # The earlier attempt's chat rows go for every reset call, as `clear_call_for_rerun` does.
    assert counts["chat_delete"] == 1
    assert set(recorded["chat_delete_chunks"][0]) == {chat_call.id, voice_call.id}


def test_clear_calls_for_rerun_resets_a_repeated_call_once():
    call = _FakeCall(metadata={"execution_key": "ex-1"})

    snapshots, counts, recorded = _run_batched_clear([call, call])

    assert len(snapshots) == 1
    assert len(recorded["created_snapshots"]) == 1
    assert recorded["lock_chunks"] == [[call.id]]
    assert len(call.call_metadata[call_rerun.ATTEMPTS_KEY]) == 1


def test_clear_calls_for_rerun_empty_input_performs_no_work():
    snapshots, counts, _ = _run_batched_clear([])

    assert snapshots == []
    assert all(count == 0 for count in counts.values())


def test_hosted_harness_rerun_paths_use_batched_clear_and_values_list():
    sim_root = Path(__file__).resolve().parents[1]
    hh_src = (sim_root / "services/hosted_harness.py").read_text(encoding="utf-8")
    rt_src = (sim_root / "views/run_test.py").read_text(encoding="utf-8")

    hh_tree = ast.parse(hh_src)
    called_names = [
        node.func.id
        for node in ast.walk(hh_tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert "clear_calls_for_rerun" in called_names
    assert "clear_call_for_rerun" not in called_names
    assert 'rerun_ids = list(call_executions.values_list("id", flat=True))' in rt_src

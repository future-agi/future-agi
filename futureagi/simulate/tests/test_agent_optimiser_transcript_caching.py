"""Unit tests for single-query transcript prefetching and lazy special_fields in agent_optimiser."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.utils.agent_optimiser import (
    _get_actual_value_for_key,
    _get_evaluations_for_call,
    _get_transcript_text,
    get_call_executions_with_details,
)


def _make_call(call_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id,
        status="completed",
        phone_number="+15550001111",
        duration_seconds=42,
        started_at=None,
        completed_at=None,
        recording_url=f"https://example.com/{call_id}.wav",
        stereo_recording_url=f"https://example.com/{call_id}-stereo.wav",
        call_summary="Resolved issue",
        scenario=None,
        row_id=None,
        call_metadata={"row_data": {"customer_name": "Ada"}, "extra_key": "extra_val"},
        overall_score=0.9,
        response_time_ms=120,
        avg_agent_latency_ms=110,
        user_interruption_count=0,
        ai_interruption_count=0,
        talk_ratio=0.5,
        user_wpm=130,
        bot_wpm=140,
        eval_outputs={"cfg-1": {"score": 1.0}},
    )


def _make_config(cfg_id: str, required_keys: list[str], mapping: dict | None = None):
    template = SimpleNamespace(
        id=f"tpl-{cfg_id}",
        name=f"tpl_{cfg_id}",
        description="desc",
        criteria="criteria",
        config={
            "output": "pass_fail",
            "required_keys": required_keys,
            "eval_type_id": "llm",
        },
        eval_tags=["voice"],
        model="gpt-4o",
    )
    return SimpleNamespace(
        id=cfg_id,
        name=f"Eval {cfg_id}",
        eval_template=template,
        mapping=mapping or {},
        config={},
        model="gpt-4o",
    )


def test_non_transcript_keys_never_call_get_transcript_text():
    """Eval configs whose keys do not request transcript never invoke _get_transcript_text."""
    call = _make_call("call-1")
    configs = [
        _make_config("cfg-1", ["recording_url", "duration", "customer_name"]),
        _make_config("cfg-2", ["audio", "call_summary", "extra_key"]),
    ]

    with patch(
        "simulate.utils.agent_optimiser._get_transcript_text",
        side_effect=AssertionError("transcript should not be loaded"),
    ) as transcript_spy:
        evaluations = _get_evaluations_for_call(call, configs)

    transcript_spy.assert_not_called()
    assert evaluations[0]["data"] == {
        "recording_url": "https://example.com/call-1.wav",
        "duration": 42,
        "customer_name": "Ada",
    }
    assert evaluations[1]["data"] == {
        "audio": "https://example.com/call-1.wav",
        "call_summary": "Resolved issue",
        "extra_key": "extra_val",
    }


def test_multiple_transcript_keys_across_configs_load_transcript_at_most_once():
    """Multiple eval configs requesting transcript load it once per call and reuse it."""
    call = _make_call("call-2")
    configs = [
        _make_config("cfg-1", ["transcript", "duration"]),
        _make_config("cfg-2", ["conversation_transcript"]),
        _make_config("cfg-3", ["input_text"], mapping={"input_text": "transcript"}),
    ]

    with patch(
        "simulate.utils.agent_optimiser._get_transcript_text",
        return_value="USER: hi\nASSISTANT: hello",
    ) as transcript_spy:
        evaluations = _get_evaluations_for_call(call, configs)

    transcript_spy.assert_called_once_with(call)
    assert evaluations[0]["data"]["transcript"] == "USER: hi\nASSISTANT: hello"
    assert (
        evaluations[1]["data"]["conversation_transcript"]
        == "USER: hi\nASSISTANT: hello"
    )
    assert evaluations[2]["data"]["input_text"] == "USER: hi\nASSISTANT: hello"


def test_get_call_executions_with_details_prefetches_transcripts_in_one_query():
    """Batch call loading issues one CallTranscript query and reuses it across summary and evals."""
    calls = [_make_call("call-a"), _make_call("call-b")]
    configs = [
        _make_config("cfg-1", ["transcript", "duration"]),
        _make_config("cfg-2", ["customer_name"]),
    ]
    rows = [
        SimpleNamespace(
            call_execution_id="call-a",
            speaker_role="user",
            content="first",
            start_time_ms=10,
            end_time_ms=20,
            confidence_score=0.95,
        ),
        SimpleNamespace(
            call_execution_id="call-a",
            speaker_role="assistant",
            content="reply",
            start_time_ms=30,
            end_time_ms=40,
            confidence_score=0.99,
        ),
        SimpleNamespace(
            call_execution_id="call-b",
            speaker_role="user",
            content="only line",
            start_time_ms=5,
            end_time_ms=15,
            confidence_score=0.9,
        ),
    ]
    test_exec = SimpleNamespace(id="exec-1", run_test=SimpleNamespace(id="rt-1"))

    call_qs = MagicMock()
    call_qs.select_related.return_value = calls
    cfg_qs = MagicMock()
    cfg_qs.select_related.return_value = configs
    tx_qs = MagicMock()
    tx_qs.order_by.return_value = rows

    with (
        patch(
            "simulate.utils.agent_optimiser.TestExecution.objects.get",
            return_value=test_exec,
        ),
        patch(
            "simulate.utils.agent_optimiser.CallExecution.objects.filter",
            return_value=call_qs,
        ),
        patch(
            "simulate.utils.agent_optimiser.SimulateEvalConfig.objects.filter",
            return_value=cfg_qs,
        ),
        patch(
            "simulate.utils.agent_optimiser.CallTranscript.objects.filter",
            return_value=tx_qs,
        ) as tx_filter,
    ):
        result = get_call_executions_with_details("exec-1")

    tx_filter.assert_called_once_with(call_execution_id__in=["call-a", "call-b"])
    tx_qs.order_by.assert_called_once_with("call_execution_id", "start_time_ms")
    assert result is not None
    assert len(result) == 2
    assert [t["content"] for t in result[0]["transcripts"]] == ["first", "reply"]
    assert (
        result[0]["evaluations"][0]["data"]["transcript"]
        == "USER: first\nASSISTANT: reply"
    )
    assert result[0]["evaluations"][1]["data"]["customer_name"] == "Ada"
    assert result[1]["evaluations"][0]["data"]["transcript"] == "USER: only line"


def test_get_transcript_text_avoids_redundant_exists_query():
    """Direct _get_transcript_text evaluates the ordered queryset once without calling .exists()."""
    call = _make_call("call-direct")
    rows = [
        SimpleNamespace(speaker_role="user", content="hello"),
        SimpleNamespace(speaker_role=None, content="mystery"),
    ]
    qs = MagicMock()
    qs.order_by.return_value = qs
    qs.__iter__.return_value = iter(rows)
    qs.exists.side_effect = AssertionError(".exists() should not be called")

    with patch(
        "simulate.utils.agent_optimiser.CallTranscript.objects.filter",
        return_value=qs,
    ):
        text = _get_transcript_text(call)

    assert text == "USER: hello\nUNKNOWN: mystery"


def test_get_actual_value_for_key_preserves_resolution_order():
    """Special fields, row_data, and call_metadata preserve existing resolution precedence."""
    call = _make_call("call-res")
    row_data = {"custom_col": "from-row"}

    assert (
        _get_actual_value_for_key("recording_url", "recording_url", call, row_data)
        == "https://example.com/call-res.wav"
    )
    assert (
        _get_actual_value_for_key("prompt", "custom_col", call, row_data) == "from-row"
    )
    assert (
        _get_actual_value_for_key("other", "extra_key", call, row_data) == "extra_val"
    )
    assert _get_actual_value_for_key("missing", "missing", call, row_data) is None

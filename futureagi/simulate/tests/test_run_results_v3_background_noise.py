"""Unit tests for per-call background noise fields in run_results_v3."""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import serializers

from simulate.models import CallExecution
from simulate.services.run_results_v3 import _background_noise_fields, build_call_rows
from simulate.views.run_results_v3 import (
    CallExecutionV3DetailResponseSerializer,
    RunCallSerializer,
    build_call_execution_detail,
)

pytestmark = pytest.mark.unit


def _fake_call(*, call_type: str = CallExecution.SimulationCallType.VOICE):
    return SimpleNamespace(
        id=uuid.uuid4(),
        row_id=None,
        simulation_call_type=call_type,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={"harness_scenario_key": "s1"},
        scenario=SimpleNamespace(name="Car caller", metadata={}),
        scenario_id=None,
        eval_outputs={},
        overall_score=None,
        conversation_metrics_data={},
        avg_agent_latency_ms=None,
        avg_stop_time_after_interruption_ms=None,
        ai_interruption_count=None,
        created_at=None,
        started_at=None,
        ended_at=None,
        completed_at=None,
        duration_seconds=12.0,
        customer_cost_cents=None,
        stt_cost_cents=None,
        llm_cost_cents=None,
        tts_cost_cents=None,
        storage_cost_cents=None,
        ended_reason=None,
        error_message=None,
        test_execution=SimpleNamespace(
            run_test_id=uuid.uuid4(),
            status="completed",
            agent_definition=None,
        ),
    )


@pytest.mark.parametrize(
    ("stored", "expected_label", "expected_on"),
    [
        ("street", "Street", True),
        ("vehicle", "In a car", True),
        ("quiet line", "Off", False),
        ("quiet_line", "Off", False),
        ("QUIET_LINE", "Off", False),
        ("cafe_chatter", "Cafe chatter", True),
    ],
)
def test_background_noise_fields_for_voice_calls(
    stored: str, expected_label: str, expected_on: bool
) -> None:
    call = _fake_call(call_type=CallExecution.SimulationCallType.VOICE)
    scenario = SimpleNamespace(background_noise=stored)

    assert _background_noise_fields(call, scenario) == {
        "background_noise": stored,
        "background_noise_label": expected_label,
        "background_noise_on": expected_on,
    }


def test_background_noise_fields_null_for_chat_or_missing_scenario() -> None:
    chat_call = _fake_call(call_type=CallExecution.SimulationCallType.TEXT)
    scenario = SimpleNamespace(background_noise="street")
    expected_null = {
        "background_noise": None,
        "background_noise_label": None,
        "background_noise_on": None,
    }
    assert _background_noise_fields(chat_call, scenario) == expected_null

    voice_call = _fake_call(call_type=CallExecution.SimulationCallType.VOICE)
    assert _background_noise_fields(voice_call, None) == expected_null
    assert (
        _background_noise_fields(voice_call, SimpleNamespace(background_noise=""))
        == expected_null
    )


def test_build_call_rows_includes_background_noise_fields() -> None:
    voice_call = _fake_call(call_type=CallExecution.SimulationCallType.VOICE)
    chat_call = _fake_call(call_type=CallExecution.SimulationCallType.TEXT)
    execution = SimpleNamespace(run_test_id=uuid.uuid4(), status="completed")
    scenarios = {
        str(voice_call.id): SimpleNamespace(
            background_noise="vehicle",
            dataset_row_id=None,
            name="Car caller",
            instruction="Call from car",
            tests="Resolve",
            persona=None,
            sub_goals=[],
            branch=None,
        ),
        str(chat_call.id): SimpleNamespace(
            background_noise="quiet line",
            dataset_row_id=None,
            name="Chat user",
            instruction="Chat",
            tests="Resolve",
            persona=None,
            sub_goals=[],
            branch=None,
        ),
    }

    with (
        patch(
            "simulate.services.run_results_v3._authored_branches",
            return_value={},
        ),
        patch(
            "simulate.services.run_results_v3.call_agent_provider",
            return_value="livekit",
        ),
        patch(
            "simulate.services.run_results_v3.derive_call_scoring",
            return_value=SimpleNamespace(
                status="scored",
                csat_status="scored",
                csat_reason=None,
                evals={},
                missing=(),
            ),
        ),
    ):
        rows, _ = build_call_rows(
            execution,
            calls=[voice_call, chat_call],
            columns=[],
            live_eval_ids=set(),
            live_evals={},
            runnable_ids=set(),
            scenario_sources=(scenarios, {}),
        )

    by_id = {row["id"]: row for row in rows}
    voice_row = by_id[str(voice_call.id)]
    assert voice_row["background_noise"] == "vehicle"
    assert voice_row["background_noise_label"] == "In a car"
    assert voice_row["background_noise_on"] is True

    chat_row = by_id[str(chat_call.id)]
    assert chat_row["background_noise"] is None
    assert chat_row["background_noise_label"] is None
    assert chat_row["background_noise_on"] is None


@pytest.mark.parametrize(
    ("call_type", "expected"),
    [
        (
            CallExecution.SimulationCallType.VOICE,
            {
                "background_noise": "vehicle",
                "background_noise_label": "In a car",
                "background_noise_on": True,
            },
        ),
        (
            CallExecution.SimulationCallType.TEXT,
            {
                "background_noise": None,
                "background_noise_label": None,
                "background_noise_on": None,
            },
        ),
    ],
)
def test_build_call_execution_detail_includes_background_noise_fields(
    call_type: str, expected: dict[str, object]
) -> None:
    call = _fake_call(call_type=call_type)
    scenarios = {
        str(call.id): SimpleNamespace(
            background_noise="vehicle",
            dataset_row_id=None,
            name="Car caller",
            instruction="Call from car",
            tests="Resolve",
            persona=None,
            sub_goals=[],
            branch=None,
        ),
    }
    eval_qs = MagicMock()
    eval_qs.select_related.return_value = []

    patches = [
        patch(
            "simulate.services.run_results_v3.build_evaluation_catalog",
            return_value=([], set()),
        ),
        patch(
            "simulate.services.run_results_v3.runnable_eval_config_ids",
            return_value=set(),
        ),
        patch(
            "simulate.services.run_results_v3.SimulateEvalConfig.objects.filter",
            return_value=eval_qs,
        ),
        patch(
            "simulate.services.run_results_v3.call_scenario_sources",
            return_value=(scenarios, {}),
        ),
        patch(
            "simulate.services.run_results_v3._authored_branches",
            return_value={},
        ),
        patch(
            "simulate.services.run_results_v3.call_agent_provider",
            return_value="livekit",
        ),
        patch(
            "simulate.services.run_results_v3.derive_call_scoring",
            return_value=SimpleNamespace(
                status="scored",
                csat_status="scored",
                csat_reason=None,
                evals={},
                missing=(),
            ),
        ),
        patch(
            "simulate.views.run_results_v3.build_eval_configs_map",
            return_value={},
        ),
        patch(
            "simulate.views.run_results_v3.CallExecutionDetailSerializer",
            return_value=SimpleNamespace(
                data={"id": str(call.id), "transcript": [], "eval_metrics": {}}
            ),
        ),
        patch("simulate.views.run_results_v3.call_actors", return_value=[]),
        patch("simulate.views.run_results_v3.function_calls", return_value=[]),
        patch("simulate.views.run_results_v3.tagged_function_calls", return_value=[]),
        patch("simulate.views.run_results_v3.transcript_turns", return_value=[]),
        patch(
            "simulate.views.run_results_v3.receipt_sub_goal_names",
            return_value=set(),
        ),
        patch("simulate.views.run_results_v3.tool_call_count", return_value=0),
        patch("simulate.views.run_results_v3.participants", return_value=[]),
        patch("simulate.views.run_results_v3.has_customer", return_value=True),
        patch("simulate.views.run_results_v3.trial_state", return_value=None),
        patch("simulate.views.run_results_v3.earlier_attempts", return_value=[]),
        patch("simulate.views.run_results_v3.actors_enabled", return_value=False),
        patch(
            "simulate.views.run_results_v3.comparability",
            return_value={"comparable": True, "not_comparable_reason": None},
        ),
        patch("simulate.views.run_results_v3.build_visual_evidence", return_value=[]),
        patch(
            "simulate.views.run_results_v3._call_detail_recordings_kept",
            return_value=True,
        ),
    ]
    with ExitStack() as stack:
        for ctx in patches:
            stack.enter_context(ctx)
        detail = build_call_execution_detail(call)

    for key, value in expected.items():
        assert detail[key] == value


def test_response_serializers_expose_background_noise_fields() -> None:
    for serializer_cls in (RunCallSerializer, CallExecutionV3DetailResponseSerializer):
        fields = serializer_cls().fields
        assert isinstance(fields["background_noise"], serializers.CharField)
        assert fields["background_noise"].allow_null is True
        assert isinstance(fields["background_noise_label"], serializers.CharField)
        assert fields["background_noise_label"].allow_null is True
        assert isinstance(fields["background_noise_on"], serializers.BooleanField)
        assert fields["background_noise_on"].allow_null is True

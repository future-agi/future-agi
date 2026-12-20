"""Unit tests ensuring audio- and PDF-input Turing evals route to Turing Large."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core.utils.tests.test_cpe_clamp import _make_cpe


@pytest.mark.parametrize("model_name", ["turing_flash", "turing_small"])
@pytest.mark.parametrize(
    "media_types",
    [
        {"audio_url": "audio"},
        {"document": "pdf"},
        {"audio_url": "audio", "document": "pdf"},
    ],
)
def test_resolve_turing_model_promotes_flash_and_small_to_large_for_audio_and_pdf(
    model_name, media_types
):
    resolved = ModelConfigs.resolve_turing_model_for_modalities(model_name, media_types)
    assert resolved == "turing_large"


@pytest.mark.parametrize(
    ("model_name", "media_types", "expected"),
    [
        ("turing_flash", None, "turing_flash"),
        ("turing_small", {}, "turing_small"),
        ("turing_flash", {"img": "image"}, "turing_flash"),
        ("turing_large", {"audio_url": "audio"}, "turing_large"),
        ("turing_large_xl", {"audio_url": "audio"}, "turing_large_xl"),
        ("gpt-4o", {"audio_url": "audio"}, "gpt-4o"),
        ("gpt-4o", {"doc": "pdf"}, "gpt-4o"),
    ],
)
def test_resolve_turing_model_leaves_non_routable_or_other_models_unchanged(
    model_name, media_types, expected
):
    resolved = ModelConfigs.resolve_turing_model_for_modalities(model_name, media_types)
    assert resolved == expected


@pytest.mark.parametrize("configured_model", ["turing_flash", "turing_small"])
@pytest.mark.parametrize(
    "detected_media",
    [{"recording": "audio"}, {"doc": "pdf"}],
)
def test_custom_prompt_evaluator_routes_and_logs_routed_model_for_audio_and_pdf(
    configured_model, detected_media
):
    evaluator = _make_cpe("Pass/Fail")
    evaluator._model = configured_model
    evaluator._effective_model = configured_model
    evaluator._is_turing = True

    with (
        capture_logs() as logs,
        patch(
            "agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator"
            ".detect_and_build_media_blocks",
            return_value=([], detected_media),
        ),
        patch(
            "ee.turing.client.TuringClient.chat_completion",
            return_value='{"result": "Pass", "explanation": "ok"}',
        ) as chat_mock,
    ):
        result = evaluator._evaluate()

    chat_mock.assert_called_once()
    assert chat_mock.call_args.kwargs["model"] == "turing_large"
    assert evaluator._effective_model == "turing_large"
    assert result["model"] == "turing_large"

    start_events = [
        entry
        for entry in logs
        if entry.get("event") == "custom_prompt_eval_llm_call_start"
    ]
    complete_events = [
        entry for entry in logs if entry.get("event") == "custom_prompt_eval_complete"
    ]
    assert start_events
    assert complete_events
    assert start_events[-1]["model"] == "turing_large"
    assert start_events[-1]["configured_model"] == configured_model
    assert complete_events[-1]["model"] == "turing_large"
    assert complete_events[-1]["configured_model"] == configured_model


def test_custom_prompt_evaluator_logs_routed_model_on_error():
    evaluator = _make_cpe("Pass/Fail")
    evaluator._model = "turing_flash"
    evaluator._effective_model = "turing_flash"
    evaluator._is_turing = True

    with (
        capture_logs() as logs,
        patch(
            "agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator"
            ".detect_and_build_media_blocks",
            return_value=([], {"recording": "audio"}),
        ),
        patch(
            "ee.turing.client.TuringClient.chat_completion",
            side_effect=RuntimeError("boom"),
        ),
        pytest.raises(ValueError),
    ):
        evaluator._evaluate()

    error_events = [
        entry for entry in logs if entry.get("event") == "custom_prompt_eval_error"
    ]
    assert error_events
    assert error_events[-1]["model"] == "turing_large"
    assert error_events[-1]["configured_model"] == "turing_flash"


def test_custom_prompt_evaluator_keeps_turing_flash_for_non_audio_inputs():
    evaluator = _make_cpe("Pass/Fail")
    evaluator._model = "turing_flash"
    evaluator._effective_model = "turing_flash"
    evaluator._is_turing = True

    with (
        capture_logs() as logs,
        patch(
            "agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator"
            ".detect_and_build_media_blocks",
            return_value=([], {}),
        ),
        patch(
            "ee.turing.client.TuringClient.chat_completion",
            return_value='{"result": "Pass", "explanation": "ok"}',
        ) as chat_mock,
    ):
        result = evaluator._evaluate()

    chat_mock.assert_called_once()
    assert chat_mock.call_args.kwargs["model"] == "turing_flash"
    assert evaluator._effective_model == "turing_flash"
    assert result["model"] == "turing_flash"

    start_events = [
        entry
        for entry in logs
        if entry.get("event") == "custom_prompt_eval_llm_call_start"
    ]
    assert start_events[-1]["model"] == "turing_flash"
    assert "configured_model" not in start_events[-1]

"""Unit tests ensuring audio-input Turing evals route to Turing Large."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core.utils.tests.test_cpe_clamp import _make_cpe


@pytest.mark.parametrize("model_name", ["turing_flash", "turing_small"])
def test_resolve_turing_model_promotes_flash_and_small_to_large_for_audio(model_name):
    resolved = ModelConfigs.resolve_turing_model_for_modalities(
        model_name, {"audio_url": "audio"}
    )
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
    ],
)
def test_resolve_turing_model_leaves_non_audio_or_other_models_unchanged(
    model_name, media_types, expected
):
    resolved = ModelConfigs.resolve_turing_model_for_modalities(model_name, media_types)
    assert resolved == expected


@pytest.mark.parametrize("configured_model", ["turing_flash", "turing_small"])
def test_custom_prompt_evaluator_routes_audio_turing_calls_to_turing_large(
    configured_model,
):
    evaluator = _make_cpe("Pass/Fail")
    evaluator._model = configured_model
    evaluator._is_turing = True

    with (
        patch(
            "agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator"
            ".detect_and_build_media_blocks",
            return_value=([], {"recording": "audio"}),
        ),
        patch(
            "ee.turing.client.TuringClient.chat_completion",
            return_value='{"output": "Pass", "explanation": "ok"}',
        ) as chat_mock,
    ):
        evaluator._evaluate()

    chat_mock.assert_called_once()
    assert chat_mock.call_args.kwargs["model"] == "turing_large"


def test_custom_prompt_evaluator_keeps_turing_flash_for_non_audio_inputs():
    evaluator = _make_cpe("Pass/Fail")
    evaluator._model = "turing_flash"
    evaluator._is_turing = True

    with (
        patch(
            "agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator"
            ".detect_and_build_media_blocks",
            return_value=([], {}),
        ),
        patch(
            "ee.turing.client.TuringClient.chat_completion",
            return_value='{"output": "Pass", "explanation": "ok"}',
        ) as chat_mock,
    ):
        evaluator._evaluate()

    chat_mock.assert_called_once()
    assert chat_mock.call_args.kwargs["model"] == "turing_flash"

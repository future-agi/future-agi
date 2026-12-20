"""Unit tests for CustomPromptEvaluator ManagedServiceError handling."""

from unittest.mock import patch

import pytest

from agentic_eval.core.utils.tests.test_cpe_clamp import _make_cpe
from ee.licensing.activation_client import ManagedServiceError


@pytest.mark.parametrize(
    ("code", "expected_phrase"),
    [
        ("NO_ENTERPRISE_LICENSE", "turing_flash is not enabled on this install"),
        ("FEATURE_DENIED", "turing_flash is not enabled on this install"),
        ("ACTIVATION_FAILED", "turing_flash could not be activated on this install"),
    ],
)
def test_custom_prompt_evaluator_surfaces_model_name_on_managed_service_error(
    code, expected_phrase
):
    evaluator = _make_cpe("Pass/Fail")
    evaluator._model = "turing_flash"
    evaluator._is_turing = True

    with (
        patch(
            "ee.turing.client.TuringClient.chat_completion",
            side_effect=ManagedServiceError(code, "license check failed"),
        ),
        pytest.raises(ValueError, match=expected_phrase) as exc_info,
    ):
        evaluator._evaluate()

    assert "This Turing model" not in str(exc_info.value)
    assert code in str(exc_info.value)

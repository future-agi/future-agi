from unittest.mock import patch

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalSetupError,
    EvalConfigError,
)
from evaluations.engine.preprocessing import preprocess_inputs
from model_hub.views.utils.evals import failed_evaluation_reason

from .test_builtin_errors import run_body

AUDIO = ("dead_air_detection", "audio_signal_metrics")


@pytest.mark.parametrize("name", AUDIO)
def test_audio_extra_missing(name):
    with (
        patch.dict("sys.modules", {"librosa": None}),
        patch(
            "tfc.utils.storage.audio_bytes_from_url_or_base64",
            return_value=b"recording",
        ),
        pytest.raises(CodeEvalSetupError) as exc,
    ):
        run_body(name, preprocess_inputs(name, {"input_audio": "clip"}))
    assert "audio extra" in failed_evaluation_reason(exc.value)


@pytest.mark.parametrize("name", AUDIO)
def test_unreadable_recording(name):
    with (
        patch(
            "tfc.utils.storage.audio_bytes_from_url_or_base64",
            side_effect=ValueError("private detail"),
        ),
        pytest.raises(EvalConfigError) as exc,
    ):
        run_body(name, preprocess_inputs(name, {"input_audio": "clip"}))
    reason = failed_evaluation_reason(exc.value)
    assert "audio" in reason and "private detail" not in reason


def test_meteor_without_wordnet():
    with (
        patch("tfc.utils.nltk_data.ensure_nltk_data", side_effect=LookupError),
        pytest.raises(CodeEvalSetupError, match="WordNet"),
    ):
        run_body(
            "meteor_score",
            preprocess_inputs(
                "meteor_score", {"reference": "one", "hypothesis": "two"}
            ),
        )


def test_api_call_without_a_response():
    with (
        patch("urllib.request.urlopen", side_effect=TimeoutError),
        pytest.raises(EvalConfigError, match="API"),
    ):
        run_body("api_call", {"url": "https://example.test/judge"})


@pytest.mark.parametrize("status", [400, 422, 503])
def test_judge_rejection_is_distinct_from_unavailability(status):
    from urllib.error import HTTPError

    url = "https://example.test/judge"
    with patch(
        "urllib.request.urlopen",
        side_effect=HTTPError(url, status, "private", {}, None),
    ):
        if status >= 500:
            with pytest.raises(EvalConfigError, match="API"):
                run_body("api_call", {"url": url})
        else:
            result = run_body("api_call", {"url": url})
            assert result == {
                "result": 0.0,
                "reason": f"API call returned status {status}",
            }

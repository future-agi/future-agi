"""The playground says what is wrong when a retry cannot help.

The judge is replaced by the error it ended with. The status stays 400 and the
body keeps its shape; a failure nobody can explain keeps the fixed text.
"""

from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from agentic_eval.core.embeddings.serving_client import ServingUnavailableError
from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from agentic_eval.core_evals.fi_utils.exceptions import (
    MediaNotAccessibleError,
    UpstreamUnavailableError,
    UpstreamWithoutModelError,
)
from model_hub.services.provider_key_auth import ProviderKeyRejectedError
from model_hub.views import separate_evals
from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


def _playground(error):
    names = separate_evals._execute_playground_eval.__kwdefaults__
    required = (
        "runtime_config mapping eval_template org workspace model kb_id error_localizer "
        "input_data_types row_context span_context trace_context session_context "
        "call_context"
    ).split()
    with (
        capture_logs() as logs,
        patch.object(separate_evals, "run_eval_func", side_effect=error),
    ):
        response = separate_evals._execute_playground_eval(
            **dict.fromkeys(required), **names
        )
    return response, [e for e in logs if e["log_level"] == "error"]


@pytest.mark.parametrize(
    "error",
    [
        MediaNotAccessibleError(key="audio"),
        ProviderKeyRejectedError("openai"),
        ServingUnavailableError(),
        UpstreamUnavailableError("The model server did not answer."),
        UpstreamWithoutModelError("The gateway has no such model."),
        ProviderRequestRefusalError("The gateway has no such model.", status_code=404),
    ],
    ids=lambda error: type(error).__name__,
)
def test_a_failure_with_a_known_reason_is_told(error):
    response, errors = _playground(error)

    assert response.status_code == 400
    assert response.data["status"] is False
    assert response.data["message"] == response.data["result"] == str(error)
    # The runner has logged the run already.
    assert errors == []


def test_any_other_failure_keeps_the_fixed_text_and_is_logged():
    response, errors = _playground(RuntimeError("synthetic provider text"))

    assert response.status_code == 400
    assert response.data["message"] == EVALUATION_FAILED_REASON
    assert [e["event"] for e in errors] == ["eval_playground_execution_failed"]


def test_a_rejected_key_of_a_provider_still_points_to_the_settings():
    error = ProviderRequestRefusalError("Provider rejected", status_code=401)

    response, _ = _playground(error)

    assert "Settings > AI Providers" in response.data["message"]

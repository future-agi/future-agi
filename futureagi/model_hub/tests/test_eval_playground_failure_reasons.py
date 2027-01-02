"""The playground says what is wrong when a retry cannot help.

The judge is replaced by the error it ended with. The status stays 400 and the
body keeps its shape; a failure nobody can explain keeps the fixed text.
"""

from unittest.mock import patch

import httpx
import pytest
from structlog.testing import capture_logs

from agentic_eval.core.embeddings.serving_client import ServingUnavailableError
from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from agentic_eval.core_evals.fi_utils.exceptions import (
    EVAL_MODEL_AT_ITS_LIMIT,
    EVAL_MODEL_NOT_ANSWERING,
    KB_WITHOUT_TEXT,
    PROTECT_NOT_SET_UP,
    MediaNotAccessibleError,
    UpstreamUnavailableError,
    UpstreamWithoutModelError,
)
from ee.evals.llm.agent_evaluator.evaluator import (
    GradingError,
    KnowledgeBaseNotReadError,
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
    ("error", "told"),
    [
        (MediaNotAccessibleError(key="audio"), None),
        (ProviderKeyRejectedError("openai"), None),
        (ServingUnavailableError(), None),
        (UpstreamUnavailableError("http://10.0.0.1"), EVAL_MODEL_NOT_ANSWERING),
        (UpstreamWithoutModelError("x", told=PROTECT_NOT_SET_UP), PROTECT_NOT_SET_UP),
        (httpx.ConnectError("http://10.0.0.1"), EVAL_MODEL_NOT_ANSWERING),
        (ProviderRequestRefusalError("No such model.", status_code=404), None),
        (GradingError("rate_limited"), EVAL_MODEL_AT_ITS_LIMIT),
        (KnowledgeBaseNotReadError(KB_WITHOUT_TEXT), KB_WITHOUT_TEXT),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)
def test_a_failure_with_a_known_reason_is_told(error, told):
    response, errors = _playground(error)

    assert response.status_code == 400
    assert response.data["status"] is False
    expected = told or str(error)
    assert response.data["message"] == response.data["result"] == expected
    assert "10.0.0.1" not in str(response.data)
    # The runner has logged the run already.
    assert errors == []


def test_any_other_failure_keeps_the_fixed_text_and_is_logged():
    response, errors = _playground(RuntimeError("synthetic provider text"))

    assert response.status_code == 400
    assert response.data["message"] == EVALUATION_FAILED_REASON
    assert [e["event"] for e in errors] == ["eval_playground_execution_failed"]


@pytest.mark.parametrize(
    ("status_code", "guidance"),
    [
        (401, "Check your key in AI Gateway > Providers or Settings > AI Providers."),
        (403, "Check your key in AI Gateway > Providers or Settings > AI Providers."),
        (429, "Check your provider account and retry."),
    ],
)
def test_a_refusal_with_its_own_guidance_keeps_it(status_code, guidance):
    error = ProviderRequestRefusalError("Too many requests", status_code=status_code)

    response, _ = _playground(error)

    assert response.status_code == 400
    assert guidance in response.data["message"]

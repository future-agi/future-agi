"""Why a judge gave no result, told where a retry cannot help.

"Evaluation could not be completed. Please retry." hid that none of the labels fits, that
the model refuses the text, that max_tokens is too small or that the AWS key is wrong.
"""

from unittest.mock import AsyncMock

import httpx
import pytest
from botocore.exceptions import ClientError

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from ee.evals.llm.agent_evaluator.evaluator import GradingError
from ee.evals.llm.agent_evaluator.tests.v2_judge import LEGACY, V2, judge
from ee.licensing.activation_client import ManagedServiceError
from model_hub.views import separate_evals
from model_hub.views.eval_runner import _failed_reason_cell_text, _failed_row_reason
from model_hub.views.utils.evals import (
    EVALUATION_FAILED_REASON,
    failed_evaluation_reason,
)
from tracer.utils.eval import _run_failure_text

LOOPS = pytest.mark.parametrize("engine", [LEGACY, V2], ids=["python", "v2"])
ACCOUNT = "arn:aws:iam::123456789012:user/operator"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", AsyncMock())


def playground(monkeypatch, error):
    """What the Test button says."""

    def run(*args, **kwargs):
        raise error

    monkeypatch.setattr(separate_evals, "run_eval_func", run)
    names = (
        "runtime_config mapping eval_template org workspace model kb_id "
        "error_localizer input_data_types row_context span_context trace_context "
        "session_context call_context"
    )
    response = separate_evals._execute_playground_eval(**dict.fromkeys(names.split()))
    assert response.status_code == 400
    return response.data["result"]


def told(monkeypatch, error):
    """The one sentence that every place shows."""
    reasons = {
        failed_evaluation_reason(error),  # the SDK, CI, composites
        playground(monkeypatch, error),
        _failed_row_reason(error),  # the cell of a dataset
        _failed_reason_cell_text(error),  # its column of reasons
        _run_failure_text(error),  # the row of a task
    }
    assert len(reasons) == 1, reasons
    return reasons.pop()


def aws(code, status, message):
    error = ClientError(
        {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "InvokeModelWithResponseStream",
    )
    failure = RuntimeError(str(error))
    failure.__cause__ = error
    return failure


@LOOPS
def test_no_label_fits(engine, monkeypatch):
    run = judge(
        ['{"explanation": "None of them.", "result": []}'],
        engine=engine,
        output_type="choices",
        choices=["billing", "technical"],
        multi_choice=True,
    )

    assert isinstance(run.error, GradingError)
    assert "none of the evaluation's labels fits" in told(monkeypatch, run.error)


@LOOPS
@pytest.mark.parametrize("finish", ["refusal", "content_filter"])
def test_the_model_refuses_the_text(engine, finish, monkeypatch):
    run = judge([("", finish)], engine=engine)

    assert "refused to work on this text" in told(monkeypatch, run.error)


@LOOPS
@pytest.mark.parametrize("finish", ["max_tokens", "length"])
def test_max_tokens_is_too_small(engine, finish, monkeypatch):
    cut = ('{"explanation": "The answer is', finish)
    run = judge([cut], engine=engine, model_params={"max_tokens": 20})

    assert "Raise max_tokens" in told(monkeypatch, run.error)


@LOOPS
@pytest.mark.parametrize(
    "code, status, message, said",
    [
        (
            "UnrecognizedClientException",
            403,
            "The security token included in the request is invalid.",
            "The security token included in the request is invalid.",
        ),
        (
            "AccessDeniedException",
            403,
            f"User: {ACCOUNT} is not authorized to perform: bedrock:InvokeModel",
            "User: [resource] is not authorized to perform: bedrock:InvokeModel",
        ),
        (
            "ValidationException",
            400,
            "The provided model identifier is invalid.",
            "The provided model identifier is invalid.",
        ),
    ],
)
def test_what_amazon_says(engine, code, status, message, said, monkeypatch):
    run = judge([aws(code, status, message)], engine=engine)

    reason = told(monkeypatch, run.error)
    assert reason == f"Provider rejected request (HTTP {status}): {said}"
    assert "123456789012" not in reason


@LOOPS
def test_an_unknown_model(engine, monkeypatch):
    request = httpx.Request("POST", "http://gateway.internal:8080/v1/chat/completions")
    body = {"error": {"message": "model: my-model-9 does not exist"}}
    response = httpx.Response(404, json=body, request=request)
    run = judge(
        [httpx.HTTPStatusError("404", request=request, response=response)],
        engine=engine,
    )

    reason = told(monkeypatch, run.error)
    assert "model: my-model-9 does not exist" in reason
    assert "gateway.internal" not in reason


@LOOPS
@pytest.mark.parametrize(
    "limited",
    [
        ManagedServiceError("RATE_LIMITED", "slow down"),
        aws("ThrottlingException", 429, "Too many requests"),
    ],
    ids=["managed", "amazon"],
)
def test_a_rate_limit_that_lasts(engine, limited, monkeypatch):
    run = judge([limited], engine=engine)

    assert "rate limit" in told(monkeypatch, run.error)


@LOOPS
def test_what_a_retry_can_help_or_nobody_may_read_stays_neutral(engine, monkeypatch):
    for failure in (RuntimeError("socket closed: secret detail"), "No verdict here."):
        error = judge([failure], engine=engine).error
        assert failed_evaluation_reason(error) == EVALUATION_FAILED_REASON
        assert playground(monkeypatch, error) == EVALUATION_FAILED_REASON


def test_a_wrong_key_still_says_where_to_correct_it(monkeypatch):
    from ee.evals.llm.agent_evaluator.evaluator import ProviderRefusedGradingError

    error = ProviderRefusedGradingError("Provider rejected request", status_code=401)

    assert "Check your key in" in playground(monkeypatch, error)

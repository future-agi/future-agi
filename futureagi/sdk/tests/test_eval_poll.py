"""Polling GET /sdk/api/v1/new-eval/ for an async SDK evaluation.

An unfinished run costs one narrow read per poll. A settled run returns its
whole result, with a typed ``error_code`` when it failed for a known reason.
"""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.db import connection

from agentic_eval.core_evals.fi_utils.exceptions import MissingRequiredInputError
from evaluations.engine.refusals import INPUT_TOO_LARGE_NOT_SENT
from sdk.tests import test_evaluations as evaluation_fixtures

pytestmark = pytest.mark.django_db

api_key = evaluation_fixtures.api_key
eval_template = evaluation_fixtures.eval_template
sdk_client = evaluation_fixtures.sdk_client

URL = "/sdk/api/v1/new-eval/"


@contextmanager
def evaluation_statements():
    """The SQL sent for the evaluation table while the block runs."""
    from model_hub.models.evaluation import Evaluation

    table = f'"{Evaluation._meta.db_table}"'
    seen: list[str] = []

    def record(execute, sql, params, many, context):
        if table in sql:
            seen.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        yield seen


def _evaluation(user, organization, workspace, template, **fields):
    from model_hub.models.evaluation import Evaluation

    return Evaluation.objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        eval_template=template,
        input_data={"input": "hello", "output": "world"},
        eval_config={"params": {"k": 1}},
        trace_data={"span_id": "s"},
        **fields,
    )


def _poll(client, evaluation):
    return client.get(URL, {"eval_id": str(evaluation.id)})


@pytest.mark.parametrize("status", ["pending", "processing"])
def test_an_unfinished_poll_reads_only_the_status(
    sdk_client, user, organization, workspace, eval_template, status
):
    from model_hub.models.error_localizer_model import ErrorLocalizerTask
    from model_hub.models.evals_metric import EvalTemplate

    evaluation = _evaluation(
        user, organization, workspace, eval_template, status=status
    )
    with evaluation_statements() as statements:
        response = _poll(sdk_client, evaluation)

    assert response.status_code == 200, response.data
    assert response.data["result"] == {
        "eval_status": status,
        "result": "Evaluation is being processed.",
    }
    assert response["Cache-Control"] == "private, no-store"
    assert len(statements) == 1, statements
    sql = statements[0]
    assert sql.lstrip().upper().startswith("SELECT")
    assert f'"{EvalTemplate._meta.db_table}"' not in sql
    assert f'"{ErrorLocalizerTask._meta.db_table}"' not in sql
    assert '"input_data"' not in sql


def test_a_completed_poll_returns_the_whole_result_in_two_reads(
    sdk_client, user, organization, workspace, eval_template
):
    from model_hub.models.evals_metric import EvalTemplate

    evaluation = _evaluation(
        user,
        organization,
        workspace,
        eval_template,
        status="completed",
        model_name="turing_flash",
        reason="Looks right",
        runtime=1.5,
        output_type="score",
        value="0.9",
        metadata={"usage": {"total_tokens": 3}},
    )
    with evaluation_statements() as statements:
        response = _poll(sdk_client, evaluation)

    assert response.status_code == 200, response.data
    assert response.data["result"]["eval_status"] == "completed"
    result = dict(response.data["result"]["result"])
    assert str(result.pop("eval_id")) == str(evaluation.id)
    assert result == {
        "name": eval_template.name,
        "input_data": {"input": "hello", "output": "world"},
        "reason": "Looks right",
        "runtime": 1.5,
        "model": "turing_flash",
        "output_type": "score",
        "value": "0.9",
        "error_localizer_enabled": False,
    }
    assert response["Cache-Control"] == "private, no-store"
    assert len(statements) == 2, statements
    assert all(s.lstrip().upper().startswith("SELECT") for s in statements)
    # The settled read skips columns the poll never returns.
    for column in ('"eval_config"', '"trace_data"', '"data"', '"metrics"'):
        assert column not in statements[1]
    assert f'"{EvalTemplate._meta.db_table}"."config"' not in statements[1]


def test_a_failed_poll_returns_errors_denial_and_localizer_in_two_reads(
    sdk_client, user, organization, workspace, eval_template
):
    from model_hub.models.error_localizer_model import ErrorLocalizerTask

    localizer = ErrorLocalizerTask.objects.create(
        eval_template=eval_template,
        status="failed",
        error_analysis={"input": "unclear"},
        selected_input_key="input",
        error_message="Localizer could not run.",
    )
    denial = {"code": "rate_limited", "message": "Rate limit reached."}
    evaluation = _evaluation(
        user,
        organization,
        workspace,
        eval_template,
        status="failed",
        reason="Rate limit reached.",
        error_message="Rate limit reached.",
        metadata={"denial": denial},
        error_localizer_enabled=True,
        error_localizer=localizer,
    )
    with evaluation_statements() as statements:
        response = _poll(sdk_client, evaluation)

    assert response.status_code == 200, response.data
    result = response.data["result"]["result"]
    assert response.data["result"]["eval_status"] == "failed"
    assert result["error_message"] == "Rate limit reached."
    assert result["denial"] == denial
    assert result["error_code"] == "rate_limited"
    assert result["runtime"] == 0
    assert result["value"] is None
    assert result["error_localizer"] == {
        "error_analysis": {"input": "unclear"},
        "selected_input_key": "input",
        "error_message": "Localizer could not run.",
    }
    # Every attribute the response reads was in the settled read: no lazy loads.
    assert len(statements) == 2, statements
    assert all(s.lstrip().upper().startswith("SELECT") for s in statements)


def test_an_unknown_evaluation_is_not_found_and_not_cached(sdk_client):
    response = sdk_client.get(URL, {"eval_id": "00000000-0000-0000-0000-000000000000"})
    assert response.status_code == 400
    assert response["Cache-Control"] == "private, no-store"


# Stands in for the enterprise refusal class, matched by its module and name.
_Refused = type(
    "InputTooLargeNotSent",
    (Exception,),
    {
        "__module__": "ee.evals.llm.agent_evaluator.evaluator",
        "code": INPUT_TOO_LARGE_NOT_SENT,
    },
)


def _run_async(evaluation, error):
    from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

    with (
        patch("tfc.temporal.evaluations.activities.close_old_connections"),
        patch("sdk.utils.evaluations._run_eval", side_effect=error) as run,
    ):
        outcome = _run_single_evaluation_sync(str(evaluation.id))
    return outcome, run


def test_an_async_refusal_polls_as_failed_with_its_typed_code(
    sdk_client, user, organization, workspace, eval_template
):
    from sdk.utils.evaluations import StandaloneEvaluationError

    refusal = _Refused("Input is too large to grade.")
    evaluation = _evaluation(user, organization, workspace, eval_template)
    _run_async(evaluation, StandaloneEvaluationError(refusal))

    response = _poll(sdk_client, evaluation)
    assert response.status_code == 200, response.data
    assert response.data["result"]["eval_status"] == "failed"
    result = response.data["result"]["result"]
    assert result["error_code"] == INPUT_TOO_LARGE_NOT_SENT
    assert result["error_message"] == str(refusal)
    assert result["runtime"] == 0


def test_an_untyped_async_failure_polls_as_failed_with_the_fixed_reason(
    sdk_client, user, organization, workspace, eval_template
):
    from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

    evaluation = _evaluation(user, organization, workspace, eval_template)
    outcome, _run = _run_async(evaluation, RuntimeError("engine broke: judge-41c9"))

    response = _poll(sdk_client, evaluation)
    assert response.data["result"]["eval_status"] == "failed"
    result = response.data["result"]["result"]
    assert result["error_message"] == EVALUATION_FAILED_REASON
    assert "error_code" not in result
    assert outcome["error"] == EVALUATION_FAILED_REASON
    assert "judge-41c9" not in str(outcome)


def test_a_wrapped_missing_input_keeps_its_own_text(
    sdk_client, user, organization, workspace, eval_template
):
    from sdk.utils.evaluations import StandaloneEvaluationError

    message = (
        "Missing required input(s) for eval: output. Required keys: ['output']. "
        "Optional keys: []. Mapped inputs: ['input']. Map each missing key to a "
        "field in this evaluator's variable mapping."
    )
    evaluation = _evaluation(user, organization, workspace, eval_template)
    _run_async(
        evaluation, StandaloneEvaluationError(MissingRequiredInputError(message))
    )

    response = _poll(sdk_client, evaluation)
    result = response.data["result"]["result"]
    assert result["error_message"] == message


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_a_settled_run_is_not_graded_again(
    user, organization, workspace, eval_template, status
):
    evaluation = _evaluation(
        user, organization, workspace, eval_template, status=status, reason="kept"
    )
    outcome, run = _run_async(evaluation, RuntimeError("must not run"))

    run.assert_not_called()
    assert outcome == {"evaluation_id": str(evaluation.id), "status": status}
    evaluation.refresh_from_db()
    assert (evaluation.status, evaluation.reason) == (status, "kept")

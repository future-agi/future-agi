"""Optimiser run steps, row reasons, and logs use fixed neutral failure reasons.

When a model provider call fails, the evaluator and optimiser map the provider
exception to a fixed failure-class reason instead of forwarding raw provider
error text into stored run steps, row reasons, or error logs.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest
from structlog.testing import capture_logs

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]

SYNTHETIC_SECRET = "sk-synthetic-not-a-real-key-9999"
SYNTHETIC_ARN = "arn:aws:iam::000000000000:user/synthetic-caller"
PROMPT = "Answer {{q}}"


class _FakeRunStep:
    def __init__(self, step_id: str, step_number: int) -> None:
        self.id = step_id
        self.step_number = step_number
        self.status = "pending"
        self.name = f"Step {step_number}"
        self.description = ""
        self.saved_fields: list[list[str]] = []

    def save(self, update_fields=None) -> None:
        self.saved_fields.append(list(update_fields or []))


class AccessDeniedException(Exception):
    """Stand in for a dynamically generated provider SDK exception."""

    __module__ = "botocore.errorfactory"


def test_application_denials_are_not_provider_errors():
    from django.core.exceptions import PermissionDenied
    from rest_framework.exceptions import PermissionDenied as APIPermissionDenied

    from tfc.utils.optimiser_errors import (
        classify_provider_error,
        error_log_fields,
        neutral_provider_error_reason,
    )

    class Unauthorized(Exception):
        pass

    for error_type in (PermissionDenied, APIPermissionDenied, Unauthorized):
        try:
            raise error_type("private input from the application")
        except Exception as exc:
            assert classify_provider_error(exc) is None
            assert neutral_provider_error_reason(exc, "evaluation failed") == (
                "evaluation failed"
            )
            fields = error_log_fields(exc)
        assert fields["error_trace"][0]["frames"]
        assert "private input" not in repr(fields)


def _make_steps(monkeypatch):
    steps_by_num = {num: _FakeRunStep(f"step-{num}", num) for num in (1, 2, 3, 4)}
    steps_by_id = {step.id: step for step in steps_by_num.values()}
    monkeypatch.setattr(
        "simulate.utils.agent_prompt_optimiser.AgentPromptOptimiserRunStep.objects.get",
        lambda *, id: steps_by_id[id],
    )
    step_dicts = [
        {"id": step.id, "step_number": step.step_number}
        for step in steps_by_num.values()
    ]
    return steps_by_num, step_dicts


def _rows():
    return [{"agent_prompt": PROMPT, "input": {"q": "hi"}}]


def _scenarios():
    return [{"call_execution_id": "row-1", "input": {"q": "hi"}}]


def _direct_evaluator(monkeypatch, error: BaseException):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    async def failing_acompletion(**_kwargs):
        raise error

    monkeypatch.setattr(litellm, "acompletion", failing_acompletion)
    evaluator = DirectEvaluator(
        user_eval_configs=[SimpleNamespace(name="Relevance")],
        execution_model="gpt-4o",
    )
    graded = MagicMock(return_value=(1.0, "graded"))
    monkeypatch.setattr(evaluator, "_run_eval_with_config", graded)
    return evaluator, graded


def _permission_denied_error(message: str) -> litellm.PermissionDeniedError:
    return litellm.PermissionDeniedError(
        message=message,
        llm_provider="bedrock",
        model="bedrock/claude-3-5-sonnet",
        response=httpx.Response(
            status_code=403,
            request=httpx.Request("POST", "https://example.invalid"),
        ),
    )


def _make_provider_error(case: str) -> tuple[BaseException, str, str, int | None, str]:
    if case == "auth-error-with-secret":
        return (
            litellm.AuthenticationError(
                message=f"Incorrect API key provided: {SYNTHETIC_SECRET}",
                llm_provider="openai",
                model="gpt-4o",
            ),
            "provider credentials rejected",
            "AuthenticationError",
            401,
            SYNTHETIC_SECRET,
        )
    if case == "permission-denied-with-arn":
        return (
            _permission_denied_error(
                f"AccessDeniedException: User: {SYNTHETIC_ARN} is not "
                "authorized to perform: bedrock:InvokeModel"
            ),
            "provider credentials rejected",
            "PermissionDeniedError",
            403,
            SYNTHETIC_ARN,
        )
    if case == "api-error-403-with-arn":
        return (
            litellm.APIError(
                status_code=403,
                message=(
                    f"AccessDeniedException: User: {SYNTHETIC_ARN} is not "
                    "authorized to perform: bedrock:InvokeModel"
                ),
                llm_provider="bedrock",
                model="bedrock/claude-3-5-sonnet",
            ),
            "provider credentials rejected",
            "APIError",
            403,
            SYNTHETIC_ARN,
        )
    raise AssertionError(f"Unknown test case: {case}")


@pytest.mark.parametrize(
    "case",
    [
        "auth-error-with-secret",
        "permission-denied-with-arn",
        "api-error-403-with-arn",
    ],
)
def test_execution_model_auth_and_access_denied_text_kept_out_of_rows_steps_and_logs(
    monkeypatch, case
):
    pytest.importorskip("optuna")
    pytest.importorskip("gepa")

    from ee.agenthub.fix_your_agent import fix_your_agent
    from ee.agenthub.fix_your_agent.direct_evaluator import ExecutionModelCallFailed

    error, expected_reason, expected_type, expected_status, marker = (
        _make_provider_error(case)
    )
    evaluator, graded = _direct_evaluator(monkeypatch, error)

    with capture_logs() as eval_logs:
        results = evaluator.evaluate(_rows())

    assert results[0].measured is False
    assert f"model call failed: {expected_reason}" in results[0].reason
    assert marker not in results[0].reason
    assert marker not in repr(results[0].metadata)
    graded.assert_not_called()

    assert marker not in repr(eval_logs)
    [eval_failure] = [e for e in eval_logs if e["event"] == "LLM call failed"]
    assert eval_failure["error_type"] == expected_type
    assert eval_failure["status_code"] == expected_status
    assert "exc_info" not in eval_failure

    steps_by_num, step_dicts = _make_steps(monkeypatch)
    with capture_logs() as run_logs, pytest.raises(ExecutionModelCallFailed) as failed:
        fix_your_agent.FixYourAgent().optimize(
            initial_agent_prompt=PROMPT,
            scenarios=_scenarios(),
            eval_configs=[SimpleNamespace(name="Relevance")],
            optimizer_type="random_search",
            optimizer_config={"num_variations": 1},
            optimization_model="gpt-4o-mini",
            api_key="sk-synthetic-not-a-real-key",
            api_key_provider="openai",
            use_direct_evaluation=True,
            execution_model="gpt-4o",
            agent_optimiser_run_steps=step_dicts,
        )

    assert expected_reason in str(failed.value)
    assert marker not in str(failed.value)

    step_2 = steps_by_num[2]
    assert step_2.status == "failed"
    assert expected_reason in step_2.description
    assert marker not in step_2.description

    assert marker not in repr(run_logs)
    [run_failure] = [e for e in run_logs if e["event"] == "LLM call failed"]
    assert run_failure["error_type"] == expected_type
    assert run_failure["status_code"] == expected_status
    assert "exc_info" not in run_failure


def _failure_class_cases():
    detail = f"detail {SYNTHETIC_SECRET} {SYNTHETIC_ARN}"
    return [
        (
            "rate-limit",
            litellm.RateLimitError(
                message=detail, llm_provider="openai", model="gpt-4o"
            ),
            "provider rate limit exceeded",
            "RateLimitError",
            429,
        ),
        (
            "not-found",
            litellm.NotFoundError(
                message=detail, llm_provider="openai", model="gpt-4o"
            ),
            "model not available",
            "NotFoundError",
            404,
        ),
        (
            "timeout",
            litellm.Timeout(message=detail, model="gpt-4o", llm_provider="openai"),
            "provider request timed out",
            "Timeout",
            408,
        ),
        (
            "stdlib-timeout",
            TimeoutError(detail),
            "provider request timed out",
            "TimeoutError",
            None,
        ),
        (
            "service-unavailable",
            litellm.ServiceUnavailableError(
                message=detail, llm_provider="openai", model="gpt-4o"
            ),
            "provider unavailable",
            "ServiceUnavailableError",
            503,
        ),
        (
            "internal-server-error",
            litellm.InternalServerError(
                message=detail, llm_provider="openai", model="gpt-4o"
            ),
            "provider unavailable",
            "InternalServerError",
            500,
        ),
        (
            "api-connection-error",
            litellm.APIConnectionError(
                message=detail, llm_provider="openai", model="gpt-4o"
            ),
            "provider unavailable",
            "APIConnectionError",
            None,
        ),
        (
            "bad-request",
            litellm.BadRequestError(
                message=detail, model="gpt-4o", llm_provider="openai"
            ),
            "provider rejected the request",
            "BadRequestError",
            400,
        ),
        (
            "named-access-denied-class",
            AccessDeniedException(f"User: {SYNTHETIC_ARN} is not authorized"),
            "provider credentials rejected",
            "AccessDeniedException",
            None,
        ),
        (
            "plain-runtime-access-denied-text",
            RuntimeError(f"AccessDeniedException: User: {SYNTHETIC_ARN}"),
            "unexpected provider error",
            "RuntimeError",
            None,
        ),
    ]


@pytest.mark.parametrize(
    ("case_id", "error", "expected_reason", "expected_type", "expected_status"),
    _failure_class_cases(),
    ids=[case[0] for case in _failure_class_cases()],
)
def test_execution_model_failure_classes_map_to_neutral_reasons(
    monkeypatch, case_id, error, expected_reason, expected_type, expected_status
):
    del case_id
    evaluator, _ = _direct_evaluator(monkeypatch, error)

    with capture_logs() as logs:
        results = evaluator.evaluate(_rows())

    assert results[0].measured is False
    assert f"model call failed: {expected_reason}" in results[0].reason
    assert SYNTHETIC_SECRET not in results[0].reason
    assert SYNTHETIC_ARN not in results[0].reason
    assert SYNTHETIC_SECRET not in repr(results[0].metadata)
    assert SYNTHETIC_ARN not in repr(results[0].metadata)
    assert SYNTHETIC_SECRET not in repr(logs)
    assert SYNTHETIC_ARN not in repr(logs)

    [failure] = [e for e in logs if e["event"] == "LLM call failed"]
    assert failure["error_type"] == expected_type
    if expected_status is not None:
        assert failure["status_code"] == expected_status
    assert "exc_info" not in failure


def test_botocore_style_access_denied_maps_to_credentials_rejected(monkeypatch):
    class _ClientError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.response = {
                "Error": {"Code": "AccessDeniedException", "Message": message},
                "ResponseMetadata": {"HTTPStatusCode": 403},
            }

    error = _ClientError(
        f"User: {SYNTHETIC_ARN} is not authorized to perform: bedrock:InvokeModel"
    )
    evaluator, _ = _direct_evaluator(monkeypatch, error)

    with capture_logs() as logs:
        results = evaluator.evaluate(_rows())

    assert results[0].measured is False
    assert "model call failed: provider credentials rejected" in results[0].reason
    assert SYNTHETIC_ARN not in results[0].reason
    assert SYNTHETIC_ARN not in repr(results[0].metadata)
    assert SYNTHETIC_ARN not in repr(logs)
    [failure] = [e for e in logs if e["event"] == "LLM call failed"]
    assert failure["error_type"] == "_ClientError"
    assert failure["status_code"] == 403
    assert "exc_info" not in failure


@pytest.mark.parametrize(
    ("error", "expected_reason", "expected_type", "expected_status"),
    [
        (
            litellm.AuthenticationError(
                message=f"Incorrect API key provided: {SYNTHETIC_SECRET}",
                llm_provider="openai",
                model="gpt-4o",
            ),
            "provider credentials rejected",
            "AuthenticationError",
            401,
        ),
        (
            _permission_denied_error(f"User: {SYNTHETIC_ARN} is not authorized"),
            "provider credentials rejected",
            "PermissionDeniedError",
            403,
        ),
        (
            RuntimeError(f"unexpected {SYNTHETIC_SECRET} {SYNTHETIC_ARN}"),
            "baseline evaluation failed",
            "RuntimeError",
            None,
        ),
    ],
    ids=["auth-error", "permission-denied", "generic-runtime-error"],
)
def test_baseline_generic_exception_keeps_raw_text_out_of_step_2_and_logs(
    monkeypatch, error, expected_reason, expected_type, expected_status
):
    pytest.importorskip("optuna")
    pytest.importorskip("gepa")

    from ee.agent_opt.types import OptimizationResult
    from ee.agenthub.fix_your_agent import fix_your_agent
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    steps_by_num, step_dicts = _make_steps(monkeypatch)
    monkeypatch.setattr(
        DirectEvaluator,
        "evaluate",
        MagicMock(side_effect=error),
    )
    monkeypatch.setattr(
        fix_your_agent.RandomSearchOptimizer,
        "optimize",
        lambda self, **_kwargs: OptimizationResult(best_prompt=PROMPT, history=[]),
    )

    with capture_logs() as logs:
        fix_your_agent.FixYourAgent().optimize(
            initial_agent_prompt=PROMPT,
            scenarios=_scenarios(),
            eval_configs=[SimpleNamespace(name="Relevance")],
            optimizer_type="random_search",
            optimizer_config={"num_variations": 1},
            optimization_model="gpt-4o-mini",
            api_key="sk-synthetic-not-a-real-key",
            api_key_provider="openai",
            use_direct_evaluation=True,
            execution_model="gpt-4o",
            agent_optimiser_run_steps=step_dicts,
        )

    step_2 = steps_by_num[2]
    assert step_2.status == "failed"
    assert expected_reason in step_2.description
    assert SYNTHETIC_SECRET not in step_2.description
    assert SYNTHETIC_ARN not in step_2.description

    assert SYNTHETIC_SECRET not in repr(logs)
    assert SYNTHETIC_ARN not in repr(logs)
    [failure] = [e for e in logs if e["event"] == "Baseline evaluation failed"]
    assert failure["error_type"] == expected_type
    assert failure["status_code"] == expected_status
    assert "exc_info" not in failure


def _wrapped_permission_error() -> RuntimeError:
    wrapper = RuntimeError(f"Reflection failed with {SYNTHETIC_SECRET}")
    wrapper.__cause__ = _permission_denied_error(
        f"User: {SYNTHETIC_ARN} is not authorized"
    )
    return wrapper


@pytest.mark.parametrize(
    ("error", "expected_reason", "expected_type", "expected_status"),
    [
        (
            litellm.AuthenticationError(
                message=f"Incorrect API key provided: {SYNTHETIC_SECRET}",
                llm_provider="openai",
                model="gpt-4o-mini",
            ),
            "provider credentials rejected",
            "AuthenticationError",
            401,
        ),
        (
            _wrapped_permission_error(),
            "provider credentials rejected",
            "PermissionDeniedError",
            403,
        ),
        (
            RuntimeError(f"unexpected {SYNTHETIC_SECRET} {SYNTHETIC_ARN}"),
            "optimization failed",
            "RuntimeError",
            None,
        ),
    ],
    ids=["auth-error", "wrapped-permission-denied", "generic-runtime-error"],
)
def test_step_3_optimization_exception_keeps_raw_text_out_of_step_error_and_logs(
    monkeypatch, error, expected_reason, expected_type, expected_status
):
    pytest.importorskip("optuna")
    pytest.importorskip("gepa")

    from ee.agenthub.fix_your_agent import fix_your_agent

    steps_by_num, step_dicts = _make_steps(monkeypatch)
    monkeypatch.setattr(
        fix_your_agent.RandomSearchOptimizer,
        "optimize",
        MagicMock(side_effect=error),
    )

    with capture_logs() as logs, pytest.raises(RuntimeError) as exc_info:
        fix_your_agent.FixYourAgent().optimize(
            initial_agent_prompt=PROMPT,
            scenarios=_scenarios(),
            eval_configs=[SimpleNamespace(name="Relevance")],
            optimizer_type="random_search",
            optimizer_config={"num_variations": 1},
            optimization_model="gpt-4o-mini",
            api_key="sk-synthetic-not-a-real-key",
            api_key_provider="openai",
            use_direct_evaluation=True,
            execution_model="gpt-4o",
            skip_baseline=True,
            agent_optimiser_run_steps=step_dicts,
        )

    assert expected_reason in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert SYNTHETIC_SECRET not in str(exc_info.value)
    assert SYNTHETIC_ARN not in str(exc_info.value)

    step_3 = steps_by_num[3]
    assert step_3.status == "failed"
    assert expected_reason in step_3.description
    assert SYNTHETIC_SECRET not in step_3.description
    assert SYNTHETIC_ARN not in step_3.description

    assert SYNTHETIC_SECRET not in repr(logs)
    assert SYNTHETIC_ARN not in repr(logs)
    [failure] = [e for e in logs if e["event"] == "Optimization failed"]
    assert failure["optimizer_type"] == "random_search"
    assert failure["error_type"] == expected_type
    assert failure["status_code"] == expected_status
    assert "exc_info" not in failure


def test_direct_evaluator_outer_and_fallback_provider_errors_stay_neutral(monkeypatch):
    import agentic_eval.core_evals.fi_evals as fi_evals
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    auth_err = litellm.AuthenticationError(
        message=f"Incorrect API key provided: {SYNTHETIC_SECRET}",
        llm_provider="openai",
        model="gpt-4o",
    )
    evaluator = DirectEvaluator(
        user_eval_configs=[SimpleNamespace(name="Relevance")],
        execution_model="gpt-4o",
    )
    monkeypatch.setattr(evaluator, "_fill_template", MagicMock(side_effect=auth_err))

    with capture_logs() as outer_logs:
        outer_results = evaluator.evaluate(_rows())

    assert "provider credentials rejected" in outer_results[0].reason
    assert SYNTHETIC_SECRET not in outer_results[0].reason
    assert SYNTHETIC_SECRET not in repr(outer_logs)
    [outer_failure] = [
        e for e in outer_logs if e["event"] == "Evaluation failed for input"
    ]
    assert outer_failure["error_type"] == "AuthenticationError"
    assert outer_failure["status_code"] == 401
    assert "exc_info" not in outer_failure

    perm_err = _permission_denied_error(f"User: {SYNTHETIC_ARN} is not authorized")
    fallback_eval = MagicMock()
    fallback_eval.return_value.run.side_effect = perm_err
    monkeypatch.setattr(fi_evals, "LlmEvaluator", fallback_eval, raising=False)

    template = SimpleNamespace(
        id="tpl-1",
        name="Relevance",
        model="bedrock/claude-3-5-sonnet",
        config={"output": "score", "eval_type_id": "LlmEvaluator"},
        choice_scores=None,
        choices=[],
        multi_choice=False,
        output_type_normalized="percentage",
    )
    eval_cfg = SimpleNamespace(
        id="cfg-1",
        name="Relevance",
        eval_template=template,
        mapping={"question": "q"},
        config={},
    )
    direct_eval = DirectEvaluator(
        user_eval_configs=[eval_cfg],
        execution_model="gpt-4o",
    )
    with (
        capture_logs() as eval_logs,
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=perm_err,
        ),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
        patch.object(
            DirectEvaluator,
            "_call_llm_async",
            AsyncMock(return_value="an answer"),
        ),
    ):
        eval_results = direct_eval.evaluate(_rows())

    assert "provider credentials rejected" in eval_results[0].reason
    assert SYNTHETIC_ARN not in eval_results[0].reason
    assert SYNTHETIC_ARN not in repr(eval_results[0].metadata)
    assert SYNTHETIC_ARN not in repr(eval_logs)
    [runner_failure] = [e for e in eval_logs if e["event"] == "run_eval_func failed"]
    assert runner_failure["error_type"] == "PermissionDeniedError"
    assert runner_failure["status_code"] == 403
    assert "exc_info" not in runner_failure
    [direct_failure] = [e for e in eval_logs if e["event"] == "Direct eval failed"]
    assert direct_failure["error_type"] == "PermissionDeniedError"
    assert direct_failure["status_code"] == 403
    assert "exc_info" not in direct_failure

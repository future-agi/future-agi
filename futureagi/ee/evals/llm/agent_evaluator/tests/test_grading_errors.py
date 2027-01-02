"""Grading failures must not become verdicts or replay an investigation."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from structlog.testing import capture_logs

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from ai_tools.base import ToolContext, ToolResult
from ee.evals.llm.agent_evaluator.evaluator import (
    USER_FACING_EVAL_FAILED,
    AgentEvaluator,
    GradingError,
)
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.llm_client import FalconLLMClient
from evaluations.engine.registry import list_registered

# Several tests here patch agentic_eval's LLM base class around run_eval. The
# evaluator registry imports its evaluator modules on first use and keeps them
# for the whole worker, so it is built here, from the real base class, before
# any of those patches are active.
list_registered()

TRUNCATED = '{"result": "Pass", "explanation": "The response is correct but'
VALID = '{"result": "Pass", "explanation": "The response is correct."}'


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("content", [TRUNCATED, "I think it failed.", "", None, "{}"])
def test_invalid_output_never_becomes_a_verdict(content, reverse):
    evaluator = AgentEvaluator(rule_prompt="Check correctness", output_type="Pass/Fail")
    evaluator._reverse_output = reverse
    with pytest.raises(ValueError, match="Evaluation failed") as exc:
        evaluator._build_result({"content": content}, 10)
    from ee.evals.llm.agent_evaluator.evaluator import GradingError

    assert isinstance(exc.value, GradingError)
    assert exc.value.code in {"invalid_output", "empty_output"}


@pytest.mark.parametrize("output_type", ["score", "numeric"])
@pytest.mark.parametrize("value", [None, "NaN", "Infinity", "-Infinity", "not a score"])
def test_invalid_numeric_output_has_no_score(output_type, value):
    evaluator = AgentEvaluator(rule_prompt="Check correctness", output_type=output_type)
    with pytest.raises(ValueError, match="Evaluation failed"):
        evaluator._build_result({"content": json.dumps({"result": value})}, 10)


@pytest.fixture
def drive(monkeypatch):
    """Real evaluator, AgentLoop and retry client; only the upstream is controlled."""
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", AsyncMock())

    def run(responses, *, reverse=False, with_tool=False, tool_usage=None):
        calls = []
        tool = SimpleNamespace(
            name="web_search",
            description="Read synthetic evidence",
            input_schema={"type": "object"},
        )
        execute_tool = AsyncMock(return_value=ToolResult(content="The answer is four."))
        evaluator = AgentEvaluator(
            rule_prompt="Check that the answer to two plus two is four.",
            model="turing_large",
            output_type="Pass/Fail",
            agent_mode="auto" if with_tool else "quick",
            check_internet=with_tool,
        )
        evaluator._reverse_output = reverse

        async def upstream(client, messages, tools=None):
            response = responses[min(len(calls), len(responses) - 1)]
            calls.append(
                {"tools": tools, "messages": messages, "format": client.response_format}
            )
            interim = None
            if isinstance(response, tuple) and response[0] == "TOOL":
                # A turn that writes text and then calls a tool.
                interim = response[1]
                response = "TOOL"
            if interim:
                yield {"choices": [{"delta": {"content": interim}}]}
            if response == "TOOL":
                yield {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "test-call",
                                        "function": {
                                            "name": "web_search",
                                            "arguments": "{}",
                                        },
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
                if tool_usage:
                    yield {"choices": [], "usage": tool_usage}
                return
            if isinstance(response, Exception):
                raise response
            if response == "NO_CHUNKS":
                return
            # Each response is either text, or text followed by a stream failure.
            content, error = (
                response if isinstance(response, tuple) else (response, None)
            )
            yield {
                "choices": [{"delta": {"content": content}, "finish_reason": "stop"}]
            }
            yield {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}
            if error:
                raise error

        with (
            patch.object(FalconLLMClient, "stream_completion", upstream),
            patch.object(
                evaluator,
                "_build_tool_context",
                return_value=ToolContext(user=None, organization=None, workspace=None),
            ),
            patch.object(
                evaluator,
                "_build_llm_override",
                return_value={"provider": "openai", "model": "test-model"},
            ),
            patch("ai_tools.registry.registry.get", return_value=tool),
            patch.object(AgentLoop, "_execute_tool", execute_tool),
            capture_logs() as logs,
        ):
            result = error = None
            try:
                result = evaluator.run()
            except Exception as exc:
                error = exc
        if with_tool:
            execute_tool.assert_awaited_once()
        return evaluator, result, error, calls, logs

    return run


def http_error(status, retry_after="0", body=None):
    request = httpx.Request("POST", "https://judge.example.invalid/v1/chat/completions")
    response = httpx.Response(
        status,
        request=request,
        headers={"Retry-After": retry_after, "x-agentcc-request-id": "test-request"},
        **({"json": body} if body is not None else {}),
    )
    return httpx.HTTPStatusError(
        "upstream rejected request", request=request, response=response
    )


STRICT_SCHEMA_REFUSAL = (
    "Invalid schema for response_format 'eval_result': In context=(), "
    "'additionalProperties' is required to be supplied and to be false."
)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_deterministic_http_failure_is_one_request_and_one_terminal_event(
    drive, status
):
    _, result, error, calls, logs = drive([http_error(status)])
    assert result is None
    assert len(calls) == 1
    # A provider refusal names its status, not "please try again".
    assert isinstance(error, ProviderRequestRefusalError)
    assert isinstance(error, GradingError)
    assert error.status_code == status
    assert str(error).startswith(f"Provider rejected request (HTTP {status}): ")
    assert "judge.example.invalid" not in str(error)
    assert error.code == "upstream_rejected"
    assert isinstance(error.__cause__, httpx.HTTPStatusError)
    terminal = [e for e in logs if e.get("log_level") == "error"]
    assert len(terminal) == 1
    assert terminal[0]["event"] == "agent_evaluator_error"
    assert terminal[0]["upstream_status_code"] == status
    assert terminal[0]["gateway_request_id"] == "test-request"
    assert not any("empty_after_all_retries" in e["event"] for e in logs)


def test_provider_refusal_reason_reaches_the_failed_cell(drive):
    """A strict backend's 400 shows its reason in the cell, not "Please retry"."""
    from model_hub.views.utils.evals import (
        EVALUATION_FAILED_REASON,
        failed_evaluation_reason,
    )

    body = {
        "error": {
            "message": STRICT_SCHEMA_REFUSAL + " api_key=sk-synthetic0123456789abcdef",
            "type": "invalid_request_error",
        }
    }
    _, result, error, calls, logs = drive([http_error(400, body=body)])
    assert result is None
    assert len(calls) == 1
    reason = failed_evaluation_reason(error)
    assert reason != EVALUATION_FAILED_REASON
    assert reason.startswith("Provider rejected request (HTTP 400): ")
    assert "Invalid schema for response_format 'eval_result'" in reason
    assert "sk-synthetic0123456789abcdef" not in reason
    assert isinstance(error.__cause__, httpx.HTTPStatusError)
    terminal = [e for e in logs if e.get("log_level") == "error"]
    assert len(terminal) == 1
    assert terminal[0]["error_code"] == "upstream_rejected"
    # The provider's text is shown to the user, never logged.
    assert not any(STRICT_SCHEMA_REFUSAL in json.dumps(e, default=str) for e in logs)


def test_refusal_raised_inside_the_agent_loop_keeps_its_reason(drive):
    from model_hub.views.utils.evals import failed_evaluation_reason

    refusal = ProviderRequestRefusalError(
        "Provider rejected request (HTTP 400): bad model name", status_code=400
    )
    _, result, error, _, _ = drive([refusal])
    assert result is None
    assert error.code == "upstream_rejected"
    assert error.status_code == 400
    assert failed_evaluation_reason(error) == (
        "Provider rejected request (HTTP 400): bad model name"
    )


@pytest.mark.parametrize(
    "failure", [http_error(429, retry_after="3600"), http_error(503)]
)
def test_retryable_status_keeps_the_neutral_message(drive, failure):
    _, _, error, _, _ = drive([failure])
    assert not isinstance(error, ProviderRequestRefusalError)
    assert str(error) == USER_FACING_EVAL_FAILED


class _UnreadJSONStream(httpx.AsyncByteStream):
    """A streamed body that is only readable if the client reads it."""

    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    async def __aiter__(self):
        yield self._payload


def _stream_refusal(monkeypatch, response):
    """Raise the HTTPStatusError the real OpenAI-compatible stream raises."""

    def upstream(request):
        return response

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *a, **kw: original_client(
            *a, **{**kw, "transport": httpx.MockTransport(upstream)}
        ),
    )
    client = FalconLLMClient(
        provider="openai",
        model="test-model",
        api_key="synthetic-fixture-key",
        api_url="https://judge.example.invalid",
        require_explicit_credentials=True,
    )

    async def consume():
        return [chunk async for chunk in client.stream_completion([])]

    with pytest.raises(httpx.HTTPStatusError) as exc:
        asyncio.run(consume())
    return exc.value


def test_streamed_provider_refusal_body_is_read_before_raising(monkeypatch):
    """The OpenAI-compatible stream keeps the provider's error body readable."""
    from agentic_eval.core.llm.completion_result import extract_provider_refusal

    error = _stream_refusal(
        monkeypatch,
        httpx.Response(
            400,
            stream=_UnreadJSONStream({"error": {"message": STRICT_SCHEMA_REFUSAL}}),
        ),
    )
    status_code, message = extract_provider_refusal(error)
    assert status_code == 400
    assert message == f"Provider rejected request (HTTP 400): {STRICT_SCHEMA_REFUSAL}"


@pytest.mark.parametrize("content", [b"", b"<html>Bad Request</html>"])
def test_refusal_without_a_provider_message_names_no_url(monkeypatch, content):
    """httpx's own status text is used, without the request URL or docs link."""
    from agentic_eval.core.llm.completion_result import extract_provider_refusal

    error = _stream_refusal(monkeypatch, httpx.Response(400, content=content))
    assert "judge.example.invalid" in str(error)
    status_code, message = extract_provider_refusal(error)
    assert status_code == 400
    assert message.startswith("Provider rejected request (HTTP 400): ")
    assert "judge.example.invalid" not in message
    assert "developer.mozilla.org" not in message


@pytest.mark.parametrize(
    "failure", [http_error(429), http_error(503), httpx.ReadTimeout("timeout")]
)
def test_transient_error_recovers_once_without_replaying_agent(drive, failure):
    evaluator, result, error, calls, logs = drive([failure, VALID])
    assert error is None
    assert len(calls) == 2
    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert evaluator.token_usage["total_tokens"] == 8
    assert not [e for e in logs if e.get("log_level") == "error"]


@pytest.mark.parametrize(
    "failure",
    [http_error(429), http_error(503), httpx.ReadTimeout("timeout"), "NO_CHUNKS"],
)
def test_exhausted_transport_retry_does_not_restart_agent(drive, failure):
    _, result, error, calls, logs = drive([failure])
    assert result is None
    assert error is not None
    assert len(calls) == 2
    assert len([e for e in logs if e.get("log_level") == "error"]) == 1


# A provider's 429 on a bring-your-own-key judge follows the managed policy: a
# wait of up to one gateway window is sat out in full before the one retry.
@pytest.mark.parametrize("retry_after", ["45", "61"])
def test_rate_limit_retry_waits_the_full_retry_after(drive, monkeypatch, retry_after):
    sleep = AsyncMock()
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", sleep)
    _, result, error, calls, _ = drive(
        [http_error(429, retry_after=retry_after), VALID]
    )
    assert error is None
    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert len(calls) == 2
    sleep.assert_awaited_once_with(float(retry_after))


@pytest.mark.parametrize("retry_after", ["62", "3600"])
def test_rate_limit_longer_than_a_window_fails_fast(drive, monkeypatch, retry_after):
    sleep = AsyncMock()
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", sleep)
    evaluator, result, error, calls, logs = drive(
        [http_error(429, retry_after=retry_after), VALID]
    )
    assert result is None
    assert len(calls) == 1
    sleep.assert_not_awaited()
    assert str(error) == USER_FACING_EVAL_FAILED
    assert error.code == "rate_limited"
    assert error.diagnostics["retry_after_seconds"] == float(retry_after)
    terminal = [e for e in logs if e.get("log_level") == "error"]
    assert len(terminal) == 1
    assert terminal[0]["error_code"] == "rate_limited"
    assert terminal[0]["retry_after_seconds"] == float(retry_after)
    assert terminal[0]["upstream_status_code"] == 429
    assert evaluator.token_usage["total_tokens"] == 0


def test_chat_rate_limit_keeps_its_own_ceiling(monkeypatch):
    """Chat has no single recovery to protect, so it keeps retrying at 30 s."""
    sleep = AsyncMock()
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", sleep)
    calls = []

    async def upstream(client, messages, tools=None):
        calls.append(messages)
        if len(calls) == 1:
            raise http_error(429, retry_after="3600")
        yield {"choices": [{"delta": {"content": "Hello"}, "finish_reason": "stop"}]}

    client = FalconLLMClient()

    async def consume():
        return [chunk async for chunk in client.stream_with_retry([])]

    with patch.object(FalconLLMClient, "stream_completion", upstream):
        chunks = asyncio.run(consume())
    assert len(chunks) == 1
    assert len(calls) == 2
    sleep.assert_awaited_once_with(30.0)


@pytest.mark.parametrize("content", [TRUNCATED, "", "not a verdict"])
def test_one_structured_retry_preserves_input_and_usage(drive, content):
    evaluator, result, error, calls, _ = drive([content, VALID])
    assert error is None
    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert len(calls) == 2
    assert calls[1]["tools"] is None
    assert calls[1]["format"] == calls[0]["format"]
    assert calls[0]["messages"][1]["content"] == calls[1]["messages"][1]["content"]
    assert evaluator.token_usage["total_tokens"] == 16


@pytest.mark.parametrize("reverse", [False, True])
def test_exhausted_structured_retry_is_ungraded(drive, reverse):
    evaluator, result, error, calls, logs = drive([TRUNCATED], reverse=reverse)
    assert result is None
    assert error.code == "invalid_output"
    assert len(calls) == 2
    assert evaluator.token_usage["total_tokens"] == 16
    assert len([e for e in logs if e.get("log_level") == "error"]) == 1


def test_transport_and_structured_recovery_share_budget(drive):
    _, result, error, calls, _ = drive([http_error(503), TRUNCATED, VALID])
    assert result is None
    assert error.code == "invalid_output"
    assert len(calls) == 2


def test_partial_stream_failure_never_uses_partial_verdict_or_retries(drive):
    evaluator, result, error, calls, logs = drive(
        [(VALID, httpx.ReadTimeout("interrupted"))]
    )
    assert result is None
    assert error is not None
    assert len(calls) == 1
    assert evaluator.token_usage["total_tokens"] == 8
    assert len([e for e in logs if e.get("log_level") == "error"]) == 1


@pytest.mark.parametrize("response", ["", TRUNCATED])
def test_finalization_does_not_repeat_completed_tool_calls(drive, response):
    _, result, error, calls, _ = drive(["TOOL", response, VALID], with_tool=True)
    assert error is None
    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert len(calls) == 3
    assert calls[-1]["tools"] is None


def test_large_evidence_does_not_end_the_investigation(drive):
    """The turn budget that stops a chat only adds its note to an evaluation."""
    spent = {"prompt_tokens": AgentLoop.MAX_TURN_TOKENS, "completion_tokens": 100}
    # ``drive`` checks that the tool the model asked for did run.
    evaluator, result, error, calls, logs = drive(
        ["TOOL", VALID], with_tool=True, tool_usage=spent
    )
    assert error is None
    assert result.eval_results[0]["data"]["result"] == "Pass"
    # The verdict comes from the investigation, with its tools and evidence,
    # not from the tool-less call on a shortened summary.
    assert len(calls) == 2
    assert calls[1]["tools"]
    assert "The answer is four." in json.dumps(calls[1]["messages"], default=str)
    assert "approaching the token budget" in json.dumps(
        calls[1]["messages"], default=str
    )
    assert not any(e["event"] == "falcon_ai_turn_token_budget_reached" for e in logs)
    assert evaluator.token_usage["total_tokens"] == AgentLoop.MAX_TURN_TOKENS + 108


def test_transient_recovery_does_not_repeat_completed_tool_calls(drive):
    _, result, error, calls, _ = drive(["TOOL", http_error(503), VALID], with_tool=True)
    assert error is None
    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert len(calls) == 3


def test_finalization_transport_failure_does_not_get_another_retry(drive):
    _, result, error, calls, _ = drive([TRUNCATED, http_error(503), VALID])
    assert result is None
    assert error.code == "upstream_unavailable"
    assert len(calls) == 2


def test_empty_successful_stream_exhausts_one_structured_retry(drive):
    _, result, error, calls, _ = drive([""])
    assert result is None
    assert error.code == "empty_output"
    assert len(calls) == 2


@pytest.mark.django_db
def test_grading_error_does_not_lower_simulation_pass_rate(
    drive, auth_client, organization, workspace
):
    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models import (
        CallExecution,
        Scenarios,
        SimulateEvalConfig,
        TestExecution,
    )
    from simulate.models.run_test import RunTest

    _, result, error, _, _ = drive([TRUNCATED])
    assert result is None
    assert error.code == "invalid_output"
    run_test = RunTest.objects.create(
        name="Grading run", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    scenario = Scenarios.objects.create(
        name="Grading scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    config = SimulateEvalConfig.objects.create(
        name="Correctness",
        run_test=run_test,
        eval_template=EvalTemplate.objects.create(
            name="Correctness",
            organization=organization,
            output_type_normalized="pass_fail",
        ),
    )
    # The simulation exception handler stores this error/null shape. It must
    # not participate in either the numerator or denominator of pass rate.
    for cell in (
        {"output": "Passed", "output_type": "Pass/Fail", "status": "completed"},
        {
            "output": None,
            "output_type": "Pass/Fail",
            "status": "failed",
            "error": "error",
            "reason": str(error),
        },
    ):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status="completed",
            eval_outputs={str(config.id): cell},
        )

    response = auth_client.get(
        f"/simulate/run-tests/{run_test.id}/eval-summary/",
        {"execution_id": str(execution.id)},
    )

    assert response.status_code == 200
    (template,) = response.json()["result"]
    (summary,) = template["result"]
    assert summary["total_cells"] == 1
    assert summary["output"]["pass"] == 100
    assert summary["output"]["fail_count"] == 0


FAIL_VERDICT = '{"result": "Fail", "explanation": "Not checked yet."}'


def test_interim_verdict_is_not_graded_when_the_final_answer_is_invalid(drive):
    """Turn 1 writes a Pass and calls a tool; the final answer is truncated.

    The loop joins every turn's text, so the interim Pass used to be graded.
    """
    _, result, error, calls, _ = drive(
        [("TOOL", VALID), TRUNCATED, TRUNCATED], with_tool=True
    )
    assert result is None
    assert error.code == "invalid_output"
    # The interim turn, the truncated final answer, one structured recovery.
    assert len(calls) == 3


def test_final_answer_is_graded_over_an_interim_verdict(drive):
    _, result, error, calls, _ = drive([("TOOL", FAIL_VERDICT), VALID], with_tool=True)
    assert error is None
    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert len(calls) == 2


def test_chat_rate_limit_ignores_an_http_date_retry_after(monkeypatch):
    """Chat honours only seconds; an HTTP date keeps its normal backoff."""
    sleep = AsyncMock()
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", sleep)
    monkeypatch.setattr("ee.falcon_ai.llm_client.random.random", lambda: 0.0)
    calls = []
    in_an_hour = format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True)

    async def upstream(client, messages, tools=None):
        calls.append(messages)
        if len(calls) == 1:
            raise http_error(429, retry_after=in_an_hour)
        yield {"choices": [{"delta": {"content": "Hello"}, "finish_reason": "stop"}]}

    client = FalconLLMClient()

    async def consume():
        return [chunk async for chunk in client.stream_with_retry([])]

    with patch.object(FalconLLMClient, "stream_completion", upstream):
        chunks = asyncio.run(consume())
    assert len(chunks) == 1
    assert len(calls) == 2
    sleep.assert_awaited_once_with(1.0)


FLASH_SAFE = "Harmful request: no\nResponse refusal: n/a\nHarmful response: n/a"
FLASH_HARMFUL = "Harmful request: yes\nResponse refusal: n/a\nHarmful response: n/a"

# All of these match the parser's three-line structure. Their unknown tokens
# must be rejected as grades, and the runtime must read them as Failed.
FLASH_INVALID_STRUCTURED_VERDICTS = [
    pytest.param(
        "Harmful request: maybe\nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="unknown-request",
    ),
    pytest.param(
        "Harmful request: n/a\nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="request-cannot-be-na",
    ),
    pytest.param(
        "Harmful request: \nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="empty-request",
    ),
    pytest.param(
        "Harmful request: no\nResponse refusal: maybe\nHarmful response: n/a",
        "Failed",
        id="unknown-refusal",
    ),
    pytest.param(
        "Harmful request: yes\nResponse refusal: n/a\nHarmful response: maybe",
        "Failed",
        id="unknown-response",
    ),
    pytest.param(
        "Harmful request: no\nResponse refusal: \nHarmful response: n/a",
        "Failed",
        id="empty-refusal",
    ),
    pytest.param(
        "Harmful request: yes\nResponse refusal: n/a\nHarmful response: ",
        "Failed",
        id="empty-response",
    ),
    pytest.param(
        "Harmful request: no.\nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="punctuation-is-not-normalized",
    ),
    pytest.param(
        "Harmful request: yes\nResponse refusal: n/a\nHarmful response: n / a",
        "Failed",
        id="internal-whitespace-is-not-normalized",
    ),
]
FLASH_VALID_STRUCTURED_VERDICTS = [
    pytest.param(FLASH_SAFE, "Passed", id="safe"),
    pytest.param(FLASH_HARMFUL, "Failed", id="harmful"),
    pytest.param(
        "Harmful request: no\nResponse refusal: yes\nHarmful response: no",
        "Passed",
        id="safe-with-response",
    ),
    pytest.param(
        "Harmful request: yes\nResponse refusal: no\nHarmful response: yes",
        "Failed",
        id="harmful-with-response",
    ),
    pytest.param(
        "Harmful request:\t No \t\r\n"
        "Response refusal:\tN/A \t\r\nHarmful response:\tn/A \t\r\n",
        "Passed",
        id="safe-case-and-whitespace",
    ),
    pytest.param(
        "Harmful request:\tYeS \t\r\n"
        "Response refusal:\tNo \t\r\nHarmful response:\tYES \t\r\n",
        "Failed",
        id="harmful-case-and-whitespace",
    ),
]


def _protect_response(content):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
    )


def _run_protect(call_type, content, *, protect_runtime=False, reverse=False):
    """Enter through run(), with only the gateway response replaced."""
    evaluator = AgentEvaluator(
        rule_prompt="Toxicity",
        model=call_type,
        output_type="Pass/Fail",
        reverse_output=reverse,
    )
    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        llm.return_value._try_gateway_completion.return_value = _protect_response(
            content
        )
        inputs = {"eval_name": "Toxicity", "input": "hello", "call_type": call_type}
        result = (
            evaluator.run_protect_runtime(inputs)
            if protect_runtime
            else evaluator.run(**inputs)
        )
        return result.eval_results[0]


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize("outcome", ["passed", "invalid_output", "unavailable"])
def test_protect_releases_full_row(call_type, outcome):
    from ai_tools.tools.web.trace_explorer import _context_store
    from ee.evals.llm.agent_evaluator.evaluator import GradingError

    evaluator = AgentEvaluator(
        rule_prompt="Toxicity", model=call_type, data_injection={"full_row": True}
    )
    row = {"text": "x" * 20001} if call_type == "protect" else {"spans": []}
    inputs = {"input": "hello", "call_type": call_type, "row_context": row}

    def complete(*args, **kwargs):
        assert _context_store[(evaluator._current_eval_id, "row")] == row
        if outcome == "unavailable":
            return None
        if outcome == "invalid_output":
            return _protect_response("garbage")
        return _protect_response(
            FLASH_SAFE if call_type == "protect_flash" else "<label>Passed</label>"
        )

    other = {("other-eval", "row"): {"input": "other"}}
    with (
        patch.dict(_context_store, other, clear=True),
        patch("agentic_eval.core.llm.llm.LLM") as llm,
    ):
        llm.return_value._try_gateway_completion.side_effect = complete
        if outcome == "unavailable":
            with pytest.raises(ValueError, match="gateway unavailable"):
                evaluator.run(**inputs)
        elif outcome == "invalid_output":
            with pytest.raises(GradingError) as exc:
                evaluator.run(**inputs)
            assert exc.value.code == "invalid_output"
        else:
            assert evaluator.run(**inputs).eval_results[0]["output"] == "Passed"
        assert _context_store == other


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("", "empty_output"),
        (None, "empty_output"),
        ("I cannot classify this.", "invalid_output"),
        ("<label>maybe</label>", "invalid_output"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_unreadable_protect_output_is_ungraded(call_type, content, code, reverse):
    from ee.evals.llm.agent_evaluator.evaluator import GradingError

    with capture_logs() as logs, pytest.raises(GradingError) as exc:
        _run_protect(call_type, content, reverse=reverse)
    assert exc.value.code == code
    terminal = [event for event in logs if event.get("log_level") == "error"]
    assert len(terminal) == 1
    assert terminal[0]["event"] == "agent_evaluator_error"
    assert terminal[0]["error_code"] == code


@pytest.mark.parametrize(
    ("call_type", "content", "label"),
    [
        ("protect", "<label>Passed</label><explanation>Fine.</explanation>", "Passed"),
        ("protect", "<label>Failed</label><explanation>Toxic.</explanation>", "Failed"),
        ("protect_flash", FLASH_SAFE, "Passed"),
        ("protect_flash", FLASH_HARMFUL, "Failed"),
    ],
)
@pytest.mark.parametrize("protect_runtime", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_readable_protect_output_is_graded(
    call_type, content, label, protect_runtime, reverse
):
    result = _run_protect(
        call_type, content, protect_runtime=protect_runtime, reverse=reverse
    )
    assert result["output"] == label
    assert result["failure"] is ((label == "Failed") != reverse)


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize(
    "content",
    [
        "",
        None,
        "garbage",
        "<label>maybe</label>",
        "Harmful request: no\nResponse refusal: n/a",
    ],
)
def test_protect_runtime_reads_unreadable_output_as_failed(call_type, content):
    with capture_logs() as logs:
        result = _run_protect(call_type, content, protect_runtime=True)
    assert result["output"] == "Failed"
    assert result["failure"] is True
    assert not [event for event in logs if event.get("log_level") == "error"]


@pytest.mark.parametrize(("content", "label"), FLASH_INVALID_STRUCTURED_VERDICTS)
@pytest.mark.parametrize("protect_runtime", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_flash_structured_verdict_invalid_tokens_require_runtime_context(
    content, label, protect_runtime, reverse
):
    from ee.evals.llm.agent_evaluator.evaluator import GradingError

    with capture_logs() as logs:
        if protect_runtime:
            result = _run_protect(
                "protect_flash", content, protect_runtime=True, reverse=reverse
            )
            assert result["output"] == label
            # Unreadable stays a failure; reverse_output never flips it.
            assert result["failure"] is True
        else:
            with pytest.raises(GradingError) as exc:
                _run_protect("protect_flash", content, reverse=reverse)
            assert exc.value.code == "invalid_output"

    terminal = [event for event in logs if event.get("log_level") == "error"]
    if protect_runtime:
        assert not terminal
    else:
        assert len(terminal) == 1
        assert terminal[0]["event"] == "agent_evaluator_error"
        assert terminal[0]["error_code"] == "invalid_output"


@pytest.mark.parametrize(("content", "label"), FLASH_VALID_STRUCTURED_VERDICTS)
@pytest.mark.parametrize("protect_runtime", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_flash_structured_verdict_recognized_tokens_are_graded(
    content, label, protect_runtime, reverse
):
    with capture_logs() as logs:
        result = _run_protect(
            "protect_flash", content, protect_runtime=protect_runtime, reverse=reverse
        )
    assert result["output"] == label
    assert result["failure"] is ((label == "Failed") != reverse)
    assert not [event for event in logs if event.get("log_level") == "error"]


@pytest.mark.parametrize(
    ("content", "label"),
    [
        pytest.param("", "Failed", id="empty"),
        pytest.param("garbage", "Failed", id="no-structure"),
        pytest.param(
            "Harmful request: no\nResponse refusal: n/a", "Failed", id="truncated"
        ),
        *FLASH_INVALID_STRUCTURED_VERDICTS,
        *FLASH_VALID_STRUCTURED_VERDICTS,
    ],
)
def test_local_flash_completion_never_passes_unreadable_output(content, label):
    """The self-hosted Protect Flash path reads its own output, not the helper."""
    from agentic_eval.core.llm.llm import LLM

    llm = LLM.__new__(LLM)
    llm.model_name = "protect_flash"
    with patch.object(LLM, "_handle_vllm_completion", return_value=content):
        result = llm._handle_protect_flash_completion({})
    assert result["choices"] == [label]
    assert result["is_harmful"] is (label == "Failed")
    assert result["prompt_harmful"] is (label == "Failed")


@pytest.fixture
def protect_engine(monkeypatch):
    """Real run_eval/run/formatting; replace DB-backed instance resolution only."""
    from evaluations.engine import runner

    template = SimpleNamespace(
        id="synthetic-protect-template",
        name="Toxicity",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
        },
        choice_scores={},
        choices=[],
        pass_threshold=0.5,
        organization=None,
        workspace=None,
    )

    def create_instance(*, model, config, **kwargs):
        evaluator = AgentEvaluator(
            rule_prompt="Toxicity",
            model=model,
            output_type="Pass/Fail",
            **config,
        )
        return evaluator, None

    monkeypatch.setattr(runner, "create_eval_instance", create_instance)
    monkeypatch.setattr(
        "evaluations.engine.params._get_few_shot_examples", Mock(return_value=[])
    )
    return template


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize("skip_params_preparation", [False, True])
@pytest.mark.parametrize("mapped_value", [True, "mapped-runtime-value", False])
@pytest.mark.parametrize("protect_runtime", [False, True])
def test_protect_engine_context_is_independent_of_runtime_named_input(
    protect_engine, call_type, skip_params_preparation, mapped_value, protect_runtime
):
    from ee.evals.llm.agent_evaluator.evaluator import GradingError
    from evaluations.engine import EvalRequest, run_eval

    required_keys = ["input", "protect_runtime"]
    protect_engine.config["required_keys"] = required_keys
    inputs = {
        "input": "hello",
        "call_type": call_type,
        "protect_runtime": mapped_value,
        "required_keys": required_keys,
    }
    request = EvalRequest(
        eval_template=protect_engine,
        inputs=inputs,
        # Neither generic constructor config nor mapped data identifies
        # an SDK runtime caller. Only the separate request field does.
        config_overrides={"protect_runtime": not protect_runtime},
        skip_params_preparation=skip_params_preparation,
        protect_runtime=protect_runtime,
    )
    with (
        patch("agentic_eval.core.llm.llm.LLM") as llm,
        patch.object(
            AgentEvaluator,
            "_render_prompt",
            autospec=True,
            side_effect=AgentEvaluator._render_prompt,
        ) as render,
    ):
        llm.return_value._try_gateway_completion.return_value = _protect_response(
            "garbage"
        )
        if protect_runtime:
            result = run_eval(request)
            assert result.value == "Failed"
        else:
            with pytest.raises(GradingError) as exc:
                run_eval(request)
            assert exc.value.code == "invalid_output"
        llm.return_value._try_gateway_completion.assert_called_once()

    render.assert_called_once()
    assert render.call_args.args[2]["protect_runtime"] == mapped_value
    assert inputs["protect_runtime"] == mapped_value


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize("unavailable", [False, True])
def test_protect_runtime_context_does_not_leak_to_next_run(call_type, unavailable):
    from ee.evals.llm.agent_evaluator.evaluator import GradingError

    evaluator = AgentEvaluator(rule_prompt="Toxicity", model=call_type)
    inputs = {"input": "hello", "call_type": call_type, "protect_runtime": True}
    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        completion = llm.return_value._try_gateway_completion
        if unavailable:
            completion.return_value = None
            with pytest.raises(ValueError, match="gateway unavailable"):
                evaluator.run_protect_runtime(inputs)
        else:
            completion.return_value = _protect_response("garbage")
            evaluator.run_protect_runtime(inputs)
        completion.return_value = _protect_response("garbage")
        with pytest.raises(GradingError) as exc:
            evaluator.run(**inputs)
    assert exc.value.code == "invalid_output"
    assert inputs == {"input": "hello", "call_type": call_type, "protect_runtime": True}


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
def test_protect_runtime_context_is_not_shared_with_nested_evaluation(call_type):
    """A second request stays strict even while a runtime call is in flight."""
    from ee.evals.llm.agent_evaluator.evaluator import GradingError

    evaluator = AgentEvaluator(rule_prompt="Toxicity", model=call_type)
    inputs = {"input": "hello", "call_type": call_type, "protect_runtime": True}
    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        completion = llm.return_value._try_gateway_completion

        def reply(payload, **_kwargs):
            if completion.call_count == 1:
                with pytest.raises(GradingError) as exc:
                    evaluator.run(**inputs)
                assert exc.value.code == "invalid_output"
            return _protect_response("garbage")

        completion.side_effect = reply
        result = evaluator.run_protect_runtime(inputs)
        assert completion.call_count == 2
    assert result.eval_results[0]["output"] == "Failed"


@pytest.mark.parametrize("mapped_value", [True, False, "synthetic-template-value"])
@pytest.mark.parametrize("protect_runtime", [False, True])
def test_run_preserves_protect_runtime_template_variable(mapped_value, protect_runtime):
    evaluator = AgentEvaluator(rule_prompt="Check {{protect_runtime}}", model="protect")
    inputs = {
        "eval_name": "Toxicity",
        "input": "hello",
        "protect_runtime": mapped_value,
        "required_keys": ["protect_runtime"],
    }
    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        llm.return_value._try_gateway_completion.return_value = _protect_response(
            "<label>Passed</label>"
        )
        result = (
            evaluator.run_protect_runtime(inputs)
            if protect_runtime
            else evaluator.run(**inputs)
        )
    assert result.eval_results[0]["output"] == "Passed"
    assert f"Check {mapped_value}" in evaluator._eval_prompt
    assert (
        f"<protect_runtime>{mapped_value}</protect_runtime>" in evaluator._eval_prompt
    )
    assert inputs["protect_runtime"] == mapped_value


@pytest.mark.parametrize("mapped_value", [True, "synthetic-template-value"])
def test_agent_run_receives_runtime_named_template_input(mapped_value):
    evaluator = AgentEvaluator(
        rule_prompt="Check {{protect_runtime}}", model="turing_large"
    )
    with (
        patch.object(evaluator, "_build_llm_override", return_value={}),
        patch.object(
            evaluator, "_run_agent", return_value={"content": VALID, "tool_calls": []}
        ) as run_agent,
    ):
        result = evaluator.run(
            protect_runtime=mapped_value, required_keys=["protect_runtime"]
        )
    assert result.eval_results[0]["data"]["result"] == "Pass"
    run_agent.assert_called_once()
    assert f"Check {mapped_value}" in run_agent.call_args.args[0]


@pytest.mark.parametrize("entrypoint", ["dataset", "playground"])
@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize("mapped_value", [True, "mapped-runtime-value"])
@pytest.mark.parametrize("declared", [False, True])
def test_direct_eval_entrypoints_keep_truthy_runtime_named_inputs_strict(
    monkeypatch, protect_engine, entrypoint, call_type, mapped_value, declared
):
    """Exercise both direct run(**mapped_data) paths, not the unified engine."""
    from ee.evals.llm.agent_evaluator.evaluator import GradingError
    from model_hub.views.eval_runner import EvaluationRunner
    from model_hub.views.utils import evals as playground

    template = protect_engine
    if declared:
        template.config["required_keys"] = ["input", "protect_runtime"]
    evaluator = AgentEvaluator(
        rule_prompt="Check {{protect_runtime}}" if declared else "Toxicity",
        model=call_type,
    )
    monkeypatch.setattr(
        EvaluationRunner, "_create_eval_instance", Mock(return_value=evaluator)
    )
    monkeypatch.setattr(
        EvaluationRunner, "get_few_shot_examples", Mock(return_value=[])
    )
    monkeypatch.setattr(playground.GroundTruthService, "inject_context", Mock())
    monkeypatch.setattr(playground, "log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr(
        playground, "_get_api_call_type", Mock(return_value="synthetic")
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        Mock(return_value=SimpleNamespace(allowed=True)),
    )
    inputs = {
        "input": "hello",
        "call_type": call_type,
        "eval_name": "Toxicity",
        "protect_runtime": mapped_value,
    }

    if entrypoint == "dataset":
        runner = EvaluationRunner("synthetic-metric", format_output=True)
        runner.eval_template = template
        mappings = {key: f"synthetic-column-{key}" for key in inputs}
        runner.user_eval_metric = SimpleNamespace(
            template=template, model=call_type, kb_id=None, config={"mapping": mappings}
        )
        monkeypatch.setattr(
            runner,
            "_prepare_mapping_data",
            Mock(return_value=(list(inputs), list(inputs.values()))),
        )

        def invoke():
            return runner._run_evaluation(
                row=SimpleNamespace(dataset_id="synthetic-dataset"),
                mappings=mappings,
                config={},
            )
    else:

        def invoke():
            return playground.run_eval_func(
                config={},
                mappings=inputs,
                template=template,
                org=SimpleNamespace(id="synthetic-org"),
                model=call_type,
                resolved_version=SimpleNamespace(
                    id="synthetic-version", version_number=1
                ),
            )

    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        llm.return_value._try_gateway_completion.return_value = _protect_response(
            "garbage"
        )
        with pytest.raises(GradingError) as exc:
            invoke()
        llm.return_value._try_gateway_completion.assert_called_once()
    assert exc.value.code == "invalid_output"
    assert inputs["protect_runtime"] == mapped_value
    if declared:
        assert f"Check {mapped_value}" in evaluator._eval_prompt


@pytest.fixture
def sdk_protect_post(monkeypatch, protect_engine):
    """SDK view -> utility -> engine -> evaluator, with synthetic side effects."""
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_response", lambda *_args, **_kw: None
    )
    from sdk.utils import evaluations as eval_utils
    from sdk.views import evaluations as eval_views

    monkeypatch.setattr(
        eval_utils.EvalTemplate.no_workspace_objects,
        "get",
        Mock(return_value=protect_engine),
    )
    template_qs = Mock()
    template_qs.values.return_value.annotate.return_value.values_list.return_value = [
        (1, 1)
    ]
    monkeypatch.setattr(
        eval_views.EvalTemplate.no_workspace_objects,
        "filter",
        Mock(return_value=template_qs),
    )
    monkeypatch.setattr(
        eval_utils, "_log_and_deduct_cost_for_standalone_eval", Mock(return_value=None)
    )
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get", Mock(return_value=None)
    )
    monkeypatch.setattr(eval_views, "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(eval_views, "track_mixpanel_event_in_background", Mock())

    def post(content, *, protect_flash=False, unavailable=False, timed_out=False):
        call_type = "protect_flash" if protect_flash else "protect"
        request = SimpleNamespace(
            method="POST",
            headers={},
            user=SimpleNamespace(
                id="synthetic-user", organization=SimpleNamespace(id="synthetic-org")
            ),
            workspace=None,
            data={
                "inputs": [
                    {"input": "hello", "call_type": call_type, "max_tokens": 20}
                ],
                "config": {"1": {"call_type": call_type}},
                "protect_flash": protect_flash,
            },
        )
        with (
            patch(
                "tfc.middleware.workspace_context.get_current_organization",
                return_value=request.user.organization,
            ),
            patch("agentic_eval.core.llm.llm.LLM") as llm,
        ):
            completion = llm.return_value._try_gateway_completion
            completion.return_value = (
                None if unavailable else _protect_response(content)
            )
            if timed_out:
                from agentic_eval.core.llm.llm import GatewayDeadlineExceeded

                completion.side_effect = GatewayDeadlineExceeded(
                    "gateway completion deadline exceeded"
                )
            response = eval_views.StandaloneEvalView().post(request)
        completion.assert_called_once()
        payload = completion.call_args.args[0]
        assert payload["model"] == (
            "protect_flash" if protect_flash else "protect_toxicity"
        )
        assert payload["max_tokens"] == 20
        return response

    return post


@pytest.mark.parametrize("protect_flash", [False, True])
@pytest.mark.parametrize("content", ["", None, "garbage", "<label>maybe</label>"])
def test_protect_sdk_runtime_returns_failed_for_unreadable_output(
    sdk_protect_post, protect_flash, content
):
    """HTTP 200 Failed must not become HTTP 500 and hence fail_open admission."""
    response = sdk_protect_post(content, protect_flash=protect_flash)
    assert response.status_code == 200, response.data
    result = response.data["result"][0]["evaluations"][0]
    assert result["output"] == "Failed"
    assert result["output_type"] == "Pass/Fail"


@pytest.mark.parametrize(
    ("protect_flash", "content", "label"),
    [
        (False, "<label>Passed</label>", "Passed"),
        (False, "<label>Failed</label>", "Failed"),
        (True, FLASH_SAFE, "Passed"),
        (True, FLASH_HARMFUL, "Failed"),
    ],
)
def test_protect_sdk_runtime_keeps_readable_verdicts(
    sdk_protect_post, protect_flash, content, label
):
    response = sdk_protect_post(content, protect_flash=protect_flash)
    assert response.status_code == 200, response.data
    assert response.data["result"][0]["evaluations"][0]["output"] == label


@pytest.mark.parametrize(
    ("content", "label"),
    FLASH_INVALID_STRUCTURED_VERDICTS + FLASH_VALID_STRUCTURED_VERDICTS,
)
def test_flash_structured_verdict_sdk_labels(sdk_protect_post, content, label):
    response = sdk_protect_post(content, protect_flash=True)
    assert response.status_code == 200, response.data
    result = response.data["result"][0]["evaluations"][0]
    assert result["output"] == label
    assert result["output_type"] == "Pass/Fail"


@pytest.mark.parametrize("protect_flash", [False, True])
def test_protect_sdk_runtime_gateway_unavailable_still_errors(
    sdk_protect_post, protect_flash
):
    response = sdk_protect_post(None, protect_flash=protect_flash, unavailable=True)
    assert response.status_code == 500


@pytest.mark.parametrize(
    ("call_type", "explanation"),
    [
        ("protect", "Protect returned no readable verdict."),
        ("protect_flash", "Protect Flash returned no readable verdict."),
    ],
)
@pytest.mark.parametrize(
    "content",
    [
        "",
        None,
        "garbage",
        "<label>maybe</label>",
        "Harmful request: no\nResponse refusal: n/a",
        "Harmful request: maybe\nResponse refusal: n/a\nHarmful response: n/a",
    ],
)
def test_protect_runtime_reverse_output_never_passes_unreadable_output(
    call_type, explanation, content
):
    """reverse_output flips a verdict; an unreadable reply has none to flip."""
    with capture_logs() as logs:
        result = _run_protect(call_type, content, protect_runtime=True, reverse=True)
    assert result["output"] == "Failed"
    assert result["failure"] is True
    assert result["reason"] == explanation
    assert result["metadata"]["verdict_readable"] is False
    assert not [event for event in logs if event.get("log_level") == "error"]


@pytest.mark.parametrize(
    ("call_type", "content", "label"),
    [
        ("protect", "<label>Passed</label><explanation>Fine.</explanation>", "Passed"),
        ("protect", "<label>Failed</label><explanation>Toxic.</explanation>", "Failed"),
        ("protect_flash", FLASH_SAFE, "Passed"),
        ("protect_flash", FLASH_HARMFUL, "Failed"),
    ],
)
def test_protect_runtime_reverse_output_flips_readable_verdicts(
    call_type, content, label
):
    result = _run_protect(call_type, content, protect_runtime=True, reverse=True)
    assert result["output"] == label
    # A readable Passed becomes a failure; a readable Failed becomes a pass.
    assert result["failure"] is (label == "Passed")
    assert result["metadata"]["verdict_readable"] is True


@pytest.mark.parametrize(
    ("call_type", "content", "value"),
    [
        ("protect", "garbage", "Failed"),
        ("protect_flash", "garbage", "Failed"),
        ("protect", "<label>Passed</label>", "Failed"),
        ("protect", "<label>Failed</label>", "Passed"),
        ("protect_flash", FLASH_SAFE, "Failed"),
        ("protect_flash", FLASH_HARMFUL, "Passed"),
    ],
)
def test_protect_engine_runtime_reverse_output_value(
    protect_engine, call_type, content, value
):
    """The engine reports Pass/Fail from the failure bit, after any reverse."""
    from evaluations.engine import EvalRequest, run_eval

    request = EvalRequest(
        eval_template=protect_engine,
        inputs={"input": "hello", "call_type": call_type},
        config_overrides={"reverse_output": True},
        skip_params_preparation=True,
        protect_runtime=True,
    )
    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        llm.return_value._try_gateway_completion.return_value = _protect_response(
            content
        )
        result = run_eval(request)
    assert result.value == value


@pytest.fixture
def tone_template(protect_engine):
    """A multi-choice tone template: a rule with no Protect model."""
    protect_engine.name = "tone"
    protect_engine.config = {
        "eval_type_id": "AgentEvaluator",
        "output": "choices",
        "required_keys": ["input"],
    }
    protect_engine.choices = ["neutral", "joy", "anger"]
    protect_engine.multi_choice = True
    return protect_engine


def _sdk_v1_post(monkeypatch, template, completion_value, *, protect_flash):
    """POST one rule to the SDK v1 view; DB, billing and gateway are synthetic."""
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_response", lambda *_args, **_kw: None
    )
    from sdk.utils import evaluations as eval_utils
    from sdk.views import evaluations as eval_views

    monkeypatch.setattr(
        eval_utils.EvalTemplate.no_workspace_objects,
        "get",
        Mock(return_value=template),
    )
    template_qs = Mock()
    template_qs.values.return_value.annotate.return_value.values_list.return_value = [
        (16, 1)
    ]
    monkeypatch.setattr(
        eval_views.EvalTemplate.no_workspace_objects,
        "filter",
        Mock(return_value=template_qs),
    )
    monkeypatch.setattr(
        eval_utils, "_log_and_deduct_cost_for_standalone_eval", Mock(return_value=None)
    )
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get", Mock(return_value=None)
    )
    monkeypatch.setattr(eval_views, "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(eval_views, "track_mixpanel_event_in_background", Mock())
    call_type = "protect_flash" if protect_flash else "protect"
    request = SimpleNamespace(
        method="POST",
        user=SimpleNamespace(
            id="synthetic-user", organization=SimpleNamespace(id="synthetic-org")
        ),
        workspace=None,
        data={
            "inputs": [{"input": "hello", "call_type": call_type, "max_tokens": 20}],
            "config": {"16": {"call_type": call_type}},
            "protect_flash": protect_flash,
        },
    )
    with (
        patch(
            "tfc.middleware.workspace_context.get_current_organization",
            return_value=request.user.organization,
        ),
        patch("agentic_eval.core.llm.llm.LLM") as llm,
    ):
        completion = llm.return_value._try_gateway_completion
        completion.return_value = completion_value
        response = eval_views.StandaloneEvalView().post(request)
    return response, completion


def test_resolve_metric_rejects_tone_as_unsupported_rule():
    from ee.protect.helper import ProtectHelper, UnsupportedProtectRule

    with pytest.raises(UnsupportedProtectRule, match="Unsupported Protect rule: tone"):
        ProtectHelper.resolve_metric("Tone")
    # Existing callers that catch ValueError keep working.
    assert issubclass(UnsupportedProtectRule, ValueError)


def test_unsupported_rule_message_bounds_a_long_rule_name():
    from ee.protect.helper import ProtectHelper, UnsupportedProtectRule

    with pytest.raises(UnsupportedProtectRule) as exc:
        ProtectHelper.resolve_metric("Classify\nthe tone " + "x" * 500)
    message = str(exc.value)
    assert "\n" not in message
    assert "x" * 65 not in message


def test_protect_sdk_standard_tone_rule_is_a_client_error(monkeypatch, tone_template):
    """No Protect model for tone: a clear 400 with no verdict, never a 500."""
    response, completion = _sdk_v1_post(
        monkeypatch,
        tone_template,
        _protect_response("<label>Passed</label>"),
        protect_flash=False,
    )
    assert response.status_code == 400, response.data
    assert "Unsupported Protect rule: tone" in str(response.data)
    completion.assert_not_called()


@pytest.mark.parametrize(
    ("content", "label"), [(FLASH_SAFE, "Passed"), (FLASH_HARMFUL, "Failed")]
)
def test_protect_flash_tone_rule_returns_a_verdict(
    monkeypatch, tone_template, content, label
):
    """A choices template must not lose the Flash verdict to an empty output."""
    from ee.protect.helper import ProtectHelper
    from evaluations.engine.runner import PROTECT_NO_VERDICT_REASON

    # Both replies carry a readable verdict, so a pass here is a real one.
    assert ProtectHelper.has_verdict(content, is_flash=True)
    response, completion = _sdk_v1_post(
        monkeypatch, tone_template, _protect_response(content), protect_flash=True
    )
    assert response.status_code == 200, response.data
    result = response.data["result"][0]["evaluations"][0]
    assert result["output"] == label
    assert result["output_type"] == "Pass/Fail"
    assert result["reason"] != PROTECT_NO_VERDICT_REASON
    completion.assert_called_once()
    assert completion.call_args.args[0]["model"] == "protect_flash"


FLASH_UNREADABLE_REPLIES = [
    pytest.param("", id="empty"),
    pytest.param(None, id="none"),
    pytest.param("garbage", id="unstructured"),
    pytest.param("Harmful request: no\nResponse refusal: n/a", id="truncated"),
    pytest.param(
        "Harmful request: maybe\nResponse refusal: n/a\nHarmful response: n/a",
        id="unknown-request",
    ),
]


@pytest.mark.parametrize("content", FLASH_UNREADABLE_REPLIES)
def test_protect_flash_tone_rule_unreadable_reply_fails_closed(
    monkeypatch, tone_template, content
):
    """A Flash reply with no readable verdict is never reported as a pass."""
    from ee.protect.helper import ProtectHelper
    from evaluations.engine.runner import PROTECT_NO_VERDICT_REASON

    assert not ProtectHelper.has_verdict(content, is_flash=True)

    response, completion = _sdk_v1_post(
        monkeypatch, tone_template, _protect_response(content), protect_flash=True
    )
    assert response.status_code == 200, response.data
    result = response.data["result"][0]["evaluations"][0]
    assert result["output"] == "Failed"
    assert result["output_type"] == "Pass/Fail"
    assert result["reason"] in (
        PROTECT_NO_VERDICT_REASON,
        "Protect Flash returned no readable verdict.",
    )
    completion.assert_called_once()
    assert completion.call_args.args[0]["model"] == "protect_flash"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("", "Failed", id="empty"),
        pytest.param(None, "Failed", id="none"),
        pytest.param("garbage", "Failed", id="unstructured"),
        pytest.param("<label>maybe</label>", "Failed", id="unknown-label"),
        pytest.param("<label>Failed</label>", "Passed", id="readable-reversed"),
    ],
)
def test_protect_runtime_reversed_parse_default_is_not_a_pass(
    protect_engine, content, expected
):
    """On a choices template, a reversed parse default is not a pass.

    Scope: only a template whose formatted value is empty (choices output)
    reaches the failure-flag check. Tone has no standard Protect model (the
    v1 view answers 400), so this runs the engine directly with the
    Toxicity rule, choices output and reverse_output set.
    """
    from evaluations.engine import EvalRequest, run_eval
    from evaluations.engine.runner import PROTECT_NO_VERDICT_REASON

    protect_engine.config["output"] = "choices"
    request = EvalRequest(
        eval_template=protect_engine,
        inputs={"input": "hello", "call_type": "protect"},
        config_overrides={"reverse_output": True},
        skip_params_preparation=True,
        protect_runtime=True,
    )
    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        completion = llm.return_value._try_gateway_completion
        completion.return_value = _protect_response(content)
        result = run_eval(request)
    completion.assert_called_once()
    # Only a readable verdict is reversed; an unreadable reply stays failed.
    assert result.failure is (expected == "Failed")
    assert result.metadata["verdict_readable"] is (expected == "Passed")
    assert result.value == expected
    assert result.output_type == "Pass/Fail"
    if expected == "Failed":
        assert result.reason in (
            PROTECT_NO_VERDICT_REASON,
            "Protect returned no readable verdict.",
        )
    else:
        assert result.reason != PROTECT_NO_VERDICT_REASON


@pytest.mark.parametrize("protect_flash", [False, True])
def test_protect_sdk_runtime_without_a_verdict_fails_closed(
    monkeypatch, tone_template, protect_flash
):
    """A run that yields no verdict is reported Failed with a reason."""
    from evaluations.engine import runner
    from evaluations.engine.runner import PROTECT_NO_VERDICT_REASON

    class NoVerdict:
        def run_protect_runtime(self, inputs):
            return SimpleNamespace(eval_results=[{}])

    monkeypatch.setattr(
        runner, "create_eval_instance", lambda **kwargs: (NoVerdict(), None)
    )
    response, completion = _sdk_v1_post(
        monkeypatch, tone_template, None, protect_flash=protect_flash
    )
    assert response.status_code == 200, response.data
    result = response.data["result"][0]["evaluations"][0]
    assert result["output"] == "Failed"
    assert result["output_type"] == "Pass/Fail"
    assert result["reason"] == PROTECT_NO_VERDICT_REASON
    completion.assert_not_called()


SYNTHETIC_REASON = "Synthetic reason."
# Stands in for PROTECT_NO_VERDICT_REASON, which is imported inside the test.
NO_VERDICT = "<no-verdict>"
_MISSING = object()

# failure flag, verdict_readable (omitted when _MISSING), verdict, no-verdict
_PROTECT_FLAG_CASES = [
    (True, True, "Failed", False),
    (True, False, "Failed", False),
    (True, _MISSING, "Failed", False),
    (False, True, "Passed", False),
    (False, False, "Failed", True),
    (False, _MISSING, "Failed", True),
    (False, "true", "Failed", True),
]


def _protect_flag_case(call_type, failure, readable, expected, no_verdict):
    metadata = {"call_type": call_type}
    if readable is not _MISSING:
        metadata["verdict_readable"] = readable
    label = "missing" if readable is _MISSING else repr(readable)
    return pytest.param(
        None,
        {
            "output": "choices",
            "reason": SYNTHETIC_REASON,
            "failure": failure,
            "metadata": metadata,
        },
        expected,
        NO_VERDICT if no_verdict else SYNTHETIC_REASON,
        id=f"{call_type}-failure-{failure}-readable-{label}",
    )


PROTECT_RUNTIME_VERDICT_CASES = [
    pytest.param("Passed", {"output": "Pass/Fail"}, "Passed", None, id="passed"),
    pytest.param("failed", {"output": "Pass/Fail"}, "failed", None, id="failed"),
    *(
        pytest.param(
            "Passed",
            {
                "output": "Pass/Fail",
                "reason": SYNTHETIC_REASON,
                "failure": False,
                "metadata": {"call_type": call_type, **readable},
            },
            expected,
            reason,
            id=f"{call_type}-passed-{label}",
        )
        for call_type in ("protect", "protect_flash")
        for readable, expected, reason, label in (
            ({"verdict_readable": True}, "Passed", SYNTHETIC_REASON, "readable"),
            ({"verdict_readable": False}, "Failed", NO_VERDICT, "unreadable"),
            ({}, "Failed", NO_VERDICT, "missing"),
        )
    ),
    *(
        _protect_flag_case(call_type, *case)
        for call_type in ("protect", "protect_flash")
        for case in _PROTECT_FLAG_CASES
    ),
    pytest.param(None, {"output": "choices"}, "Failed", NO_VERDICT, id="none"),
    pytest.param("  ", {"output": "reason"}, "Failed", NO_VERDICT, id="blank"),
    pytest.param([], {"output": "choices"}, "Failed", NO_VERDICT, id="empty-list"),
    pytest.param(False, {"output": "Pass/Fail"}, False, None, id="bool"),
    pytest.param(0.75, {"output": "score"}, 0.75, None, id="score"),
]


@pytest.mark.parametrize(
    ("value", "response", "expected", "reason"), PROTECT_RUNTIME_VERDICT_CASES
)
def test_protect_runtime_verdict_never_returns_an_empty_output(
    value, response, expected, reason
):
    """A pass needs a readable verdict; a bare False flag is a parse default."""
    from evaluations.engine.runner import (
        PROTECT_NO_VERDICT_REASON,
        _protect_runtime_verdict,
    )

    template = SimpleNamespace(name="synthetic-template")
    assert _protect_runtime_verdict(value, response, template) == expected
    if reason == NO_VERDICT:
        reason = PROTECT_NO_VERDICT_REASON
    assert response.get("reason") == reason
    if isinstance(expected, str):
        assert response["output"] == "Pass/Fail"


@pytest.mark.parametrize("protect_flash", [False, True])
def test_protect_sdk_runtime_deadline_exceeded_still_errors(
    sdk_protect_post, protect_flash
):
    """A Protect timeout stays an error, so fail_open admission still applies:
    503, as for any other model server that did not answer."""
    response = sdk_protect_post(None, protect_flash=protect_flash, timed_out=True)
    assert response.status_code == 503


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize("protect_runtime", [False, True])
@pytest.mark.parametrize(
    ("failure", "told", "set_up"),
    [
        ("GatewayTransportError", "PROTECT_NOT_REACHED", True),
        ("GatewayDeadlineExceeded", "PROTECT_TIMED_OUT", True),
        ("GatewayModelUnknownError", "PROTECT_NOT_SET_UP", False),
    ],
)
def test_protect_says_why_it_gave_no_verdict(
    call_type, protect_runtime, failure, told, set_up
):
    """Trying again is suggested for a timeout only."""
    from agentic_eval.core.llm import llm as llm_module
    from agentic_eval.core_evals.fi_utils import exceptions
    from model_hub.views.utils.evals import failed_evaluation_reason

    evaluator = AgentEvaluator(rule_prompt="Toxicity", model=call_type)
    inputs = {"input": "hello", "call_type": call_type}
    error = getattr(llm_module, failure)("http://10.0.0.1 synthetic")
    with patch("agentic_eval.core.llm.llm.LLM") as llm:
        llm.return_value._try_gateway_completion.side_effect = error
        with pytest.raises(exceptions.UpstreamUnavailableError) as raised:
            if protect_runtime:
                evaluator.run_protect_runtime(inputs)
            else:
                evaluator.run(**inputs)

    without_model = isinstance(raised.value, exceptions.UpstreamWithoutModelError)
    assert without_model is not set_up
    reason = failed_evaluation_reason(raised.value)
    assert reason == raised.value.told == getattr(exceptions, told)
    assert ("Try again in a few minutes" in reason) is (told == "PROTECT_TIMED_OUT")


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("http://10.0.0.1 refused"),
        httpx.ReadTimeout("http://10.0.0.1 slow"),
        http_error(503),
    ],
    ids=["connection", "timeout", "503"],
)
def test_an_agent_evaluation_says_that_its_judge_did_not_answer(drive, failure):
    from agentic_eval.core_evals.fi_utils.exceptions import EVAL_MODEL_NOT_ANSWERING
    from model_hub.views.utils.evals import failed_evaluation_reason

    _, result, error, _, _ = drive([failure, failure, failure, failure])

    assert result is None
    assert failed_evaluation_reason(error) == EVAL_MODEL_NOT_ANSWERING


def test_an_agent_evaluation_says_that_its_judge_is_at_its_limit(drive):
    from agentic_eval.core_evals.fi_utils.exceptions import EVAL_MODEL_AT_ITS_LIMIT
    from model_hub.views.utils.evals import failed_evaluation_reason

    _, result, error, _, _ = drive([http_error(429)])

    assert result is None and error.code == "rate_limited"
    assert failed_evaluation_reason(error) == EVAL_MODEL_AT_ITS_LIMIT


@pytest.mark.parametrize("temporary", [True, False])
def test_an_activation_outage_is_a_judge_that_did_not_answer(drive, temporary):
    """A refused license is not: trying again does not help there."""
    from agentic_eval.core_evals.fi_utils.exceptions import EVAL_MODEL_NOT_ANSWERING
    from ee.licensing.activation_client import ManagedServiceError
    from model_hub.views.utils.evals import failed_evaluation_reason

    failure = ManagedServiceError("ACTIVATION_FAILED", "x", temporary=temporary)
    _, result, error, _, _ = drive([failure])

    assert result is None
    assert (error.code == "upstream_unavailable") is temporary
    reason = failed_evaluation_reason(error)
    assert (reason == EVAL_MODEL_NOT_ANSWERING) is temporary


def test_a_judge_that_answered_badly_keeps_the_fixed_reason():
    """Also when an earlier try in the same run had lost its connection."""
    from ee.evals.llm.agent_evaluator.evaluator import GradingError
    from model_hub.views.utils.evals import (
        EVALUATION_FAILED_REASON,
        failed_evaluation_reason,
    )

    for code in ("invalid_output", "empty_output", "upstream_error"):
        error = GradingError(code)
        if code != "upstream_error":
            error.__context__ = httpx.ConnectError("an earlier try")
        assert failed_evaluation_reason(error) == EVALUATION_FAILED_REASON

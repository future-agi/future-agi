from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_utils.exceptions import UpstreamUnavailableError
from ee.agenthub.deterministic_agent.deterministic_agent import (
    DeterministicAgent,
    ExpectedRefusal,
)

PAYLOAD = {
    "inputs": ["yes"],
    "input_type": ["text"],
    "choices": ["yes", "no"],
    "rule_prompt": "Is the answer affirmative?",
}


def _reply(content):
    choice = SimpleNamespace(message=SimpleNamespace(content=content))
    return SimpleNamespace(choices=[choice])


@pytest.fixture
def agent_transport():
    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion", return_value=None),
        patch.object(LLM, "_handle_final_fallback") as fallback,
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch("agentic_eval.core.llm.llm.litellm.completion") as transport,
    ):
        yield DeterministicAgent(), transport
        fallback.assert_not_called()


def test_empty_validation_retries_same_judge_and_parses_verdict(agent_transport):
    agent, transport = agent_transport
    call_llm = agent._call_llm

    # Only the two validation attempts need to reach the transport in this case.
    def call_stage(*, stage, **kwargs):
        if stage == "planning":
            return "Check for an affirmative answer."
        if stage == "analysis":
            return "Category: yes"
        return call_llm(stage=stage, **kwargs)

    transport.side_effect = [
        _reply(None),
        _reply('{"choices": ["yes"], "explanation": "Affirmative."}'),
    ]
    with patch.object(agent, "_call_llm", side_effect=call_stage):
        assert agent.evaluate(PAYLOAD) == {
            "choices": ["yes"],
            "explanation": "Affirmative.",
        }

    first, retry = transport.call_args_list
    assert first.kwargs["model"] == retry.kwargs["model"] == agent.llm.model_name
    assert first.kwargs["messages"] == retry.kwargs["messages"]


def test_empty_planning_reply_fails_without_later_stages(agent_transport):
    agent, transport = agent_transport
    transport.return_value = SimpleNamespace(choices=[])
    with pytest.raises(EmptyCompletionError, match="^Empty response from model$"):
        agent.evaluate(PAYLOAD)

    # Planning raises on its first empty reply; no stage sees empty text.
    models = [call.kwargs["model"] for call in transport.call_args_list]
    assert models == [agent.llm.model_name]


def test_empty_analysis_reply_fails_before_validation(agent_transport):
    agent, transport = agent_transport
    call_llm = agent._call_llm
    stages = []

    def call_stage(*, stage, **kwargs):
        stages.append(stage)
        if stage == "planning":
            return "Check for an affirmative answer."
        return call_llm(stage=stage, **kwargs)

    transport.return_value = SimpleNamespace(choices=[])
    with patch.object(agent, "_call_llm", side_effect=call_stage):
        with pytest.raises(EmptyCompletionError):
            agent.evaluate(PAYLOAD)

    assert stages == ["planning", "analysis"]
    assert transport.call_count == 1


def test_empty_fallback_reply_does_not_rerun_the_judge():
    from agentic_eval.core.llm.llm import MAX_RETRIES
    from agentic_eval.core.utils.model_config import ModelConfigs

    vertex = ModelConfigs.VERTEX_GEMINI_3_7_FLASH.model_name
    fallbacks = {vertex, ModelConfigs.OPENAI_GPT_5_1.model_name}

    # The selected judge errors on every attempt; the first fallback replies
    # with no choices.
    def transport(**kwargs):
        if kwargs["model"] in fallbacks:
            return SimpleNamespace(choices=[])
        raise RuntimeError("judge unavailable")

    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion", return_value=None),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion", side_effect=transport
        ) as create,
    ):
        # The default judge is the first fallback model; select another one.
        judge = ModelConfigs.VERTEX_GEMINI_2_5_FLASH.model_name
        agent = DeterministicAgent(model_name=judge)
        assert agent.llm.model_name == judge
        assert judge not in fallbacks
        call_llm = agent._call_llm

        def call_stage(*, stage, **kwargs):
            if stage == "planning":
                return "Check for an affirmative answer."
            if stage == "analysis":
                return "Category: yes"
            return call_llm(stage=stage, **kwargs)

        with patch.object(agent, "_call_llm", side_effect=call_stage):
            with pytest.raises(EmptyCompletionError) as exc:
                agent.evaluate(PAYLOAD)

    assert exc.value.from_fallback is True
    # One validation round only: the judge is not called again after the
    # empty fallback reply.
    models = [call.kwargs["model"] for call in create.call_args_list]
    assert models == [judge] * MAX_RETRIES + [vertex]


def _stub_early_stages(call_llm):
    # Planning and analysis are stubbed; validation reaches the transport.
    def call_stage(*, stage, **kwargs):
        if stage == "planning":
            return "Check for an affirmative answer."
        if stage == "analysis":
            return "Category: yes"
        return call_llm(stage=stage, **kwargs)

    return call_stage


def test_empty_fallback_reply_in_parse_retry_is_not_repaired():
    from agentic_eval.core.llm.llm import MAX_RETRIES
    from agentic_eval.core.utils.model_config import ModelConfigs

    vertex = ModelConfigs.VERTEX_GEMINI_3_7_FLASH.model_name
    fallbacks = {vertex, ModelConfigs.OPENAI_GPT_5_1.model_name}
    # The first validation reply has no explanation. In the parse retry the
    # judge errors on every attempt and the first fallback replies empty.
    judge_replies = [_reply('{"choices": ["yes"]}')]

    def transport(**kwargs):
        if kwargs["model"] in fallbacks:
            return SimpleNamespace(choices=[])
        if judge_replies:
            return judge_replies.pop(0)
        raise RuntimeError("judge unavailable")

    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion", return_value=None),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion", side_effect=transport
        ) as create,
    ):
        judge = ModelConfigs.VERTEX_GEMINI_2_5_FLASH.model_name
        agent = DeterministicAgent(model_name=judge)
        assert judge not in fallbacks
        with (
            patch.object(
                agent, "_call_llm", side_effect=_stub_early_stages(agent._call_llm)
            ),
            patch.object(agent, "_fix_json_response", return_value={}) as repair,
        ):
            with pytest.raises(EmptyCompletionError) as exc:
                agent.evaluate(PAYLOAD)

    assert exc.value.from_fallback is True
    # An empty fallback reply is not malformed JSON: no repair pass runs.
    repair.assert_not_called()
    models = [call.kwargs["model"] for call in create.call_args_list]
    assert models == [judge] * (1 + MAX_RETRIES) + [vertex]


def test_refused_turing_reply_records_no_usage():
    verdict = '{"choices": ["yes"], "explanation": "Affirmative."}'
    accepted_usage = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
    replies = [
        {
            "choices": [],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
        },
        {
            "choices": [{"message": {"content": verdict}}],
            "usage": dict(accepted_usage),
        },
    ]
    with patch(
        "ee.licensing.managed_ai.chat_completion", side_effect=replies
    ) as gateway:
        agent = DeterministicAgent(model_name="turing_large")
        assert agent.is_turing_model
        with patch.object(
            agent, "_call_llm", side_effect=_stub_early_stages(agent._call_llm)
        ):
            assert agent.evaluate(PAYLOAD) == {
                "choices": ["yes"],
                "explanation": "Affirmative.",
            }

    assert gateway.call_count == 2
    # The refused empty reply is not billed; the accepted verdict is.
    assert agent.token_usage == accepted_usage


def test_whitespace_turing_reply_is_retried_unbilled_and_never_repaired():
    verdict = '{"choices": ["yes"], "explanation": "Affirmative."}'
    accepted_usage = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
    replies = [
        {
            "choices": [{"message": {"content": " \n\t "}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
        },
        {
            "choices": [{"message": {"content": verdict}}],
            "usage": dict(accepted_usage),
        },
    ]
    with patch(
        "ee.licensing.managed_ai.chat_completion", side_effect=replies
    ) as gateway:
        agent = DeterministicAgent(model_name="turing_large")
        assert agent.is_turing_model
        with (
            patch.object(
                agent, "_call_llm", side_effect=_stub_early_stages(agent._call_llm)
            ),
            patch.object(agent, "_fix_json_response") as repair,
        ):
            assert agent.evaluate(PAYLOAD) == {
                "choices": ["yes"],
                "explanation": "Affirmative.",
            }

    assert gateway.call_count == 2
    # The whitespace reply is refused like an empty one: retried, not repaired,
    # and not billed.
    repair.assert_not_called()
    assert agent.token_usage == accepted_usage


def test_blank_turing_reply_outside_validation_raises():
    blank = {
        "choices": [{"message": {"content": "   "}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
    }
    with patch("ee.licensing.managed_ai.chat_completion", return_value=blank):
        agent = DeterministicAgent(model_name="turing_large")
        assert agent.is_turing_model
        with patch.object(agent, "_fix_json_response") as repair:
            with pytest.raises(EmptyCompletionError):
                agent._call_llm(
                    messages=[{"role": "user", "content": "plan"}], stage="planning"
                )

    repair.assert_not_called()
    assert agent.token_usage["total_tokens"] == 0


MESSAGES = [{"role": "user", "content": "plan"}]
AGENT_LOGGER = "ee.agenthub.deterministic_agent.deterministic_agent.logger"


def _assert_logged_as_refusal(log):
    # A refusal is logged at warning and never as an error event.
    log.error.assert_not_called()
    log.exception.assert_not_called()
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("deterministic_agent_evaluation_refused",)


def test_licence_refusal_is_returned_with_reason_and_not_logged_as_error():
    from ee.licensing.activation_client import ManagedServiceError

    refusal = ManagedServiceError(
        "NO_ENTERPRISE_LICENSE", "Managed AI requires an Enterprise license"
    )
    with (
        patch("ee.licensing.managed_ai.chat_completion", side_effect=refusal),
        patch(AGENT_LOGGER) as log,
    ):
        agent = DeterministicAgent(model_name="turing_large")
        with pytest.raises(
            ExpectedRefusal, match="^Managed AI requires an Enterprise license$"
        ):
            agent._call_llm(messages=MESSAGES, stage="planning")

    _assert_logged_as_refusal(log)


def test_other_managed_service_errors_are_still_logged_as_errors():
    from ee.licensing.activation_client import ManagedServiceError

    failure = ManagedServiceError("GATEWAY_TIMEOUT", "Managed AI gateway timed out")
    with (
        patch("ee.licensing.managed_ai.chat_completion", side_effect=failure),
        patch(AGENT_LOGGER) as log,
    ):
        agent = DeterministicAgent(model_name="turing_large")
        with pytest.raises(ValueError) as exc:
            agent._call_llm(messages=MESSAGES, stage="planning")

    assert not isinstance(exc.value, ExpectedRefusal)
    log.error.assert_called_once()


def test_api_call_refusal_on_turing_path_is_not_logged_as_error():
    refusal = ValueError("API call not allowed: insufficient_credits")
    with (
        patch("ee.licensing.managed_ai.chat_completion", side_effect=refusal),
        patch(AGENT_LOGGER) as log,
    ):
        agent = DeterministicAgent(model_name="turing_large")
        with pytest.raises(ValueError, match="API call not allowed: insufficient"):
            agent._call_llm(messages=MESSAGES, stage="planning")

    _assert_logged_as_refusal(log)


def test_api_call_refusal_on_direct_path_is_not_logged_as_error(agent_transport):
    agent, _ = agent_transport
    refusal = ValueError("API call not allowed : ", "insufficient_credits")
    with (
        patch.object(agent.llm, "_get_completion_content", side_effect=refusal),
        patch(AGENT_LOGGER) as log,
    ):
        with pytest.raises(ValueError) as exc:
            agent._call_llm(messages=MESSAGES, stage="planning")

    assert exc.value is refusal
    _assert_logged_as_refusal(log)


def test_refusal_in_parse_retry_is_returned_not_repaired(agent_transport):
    agent, _ = agent_transport
    refusal = ValueError("API call not allowed: insufficient_credits")

    def call_stage(*, stage, **kwargs):
        if stage == "planning":
            return "Check for an affirmative answer."
        if stage == "analysis":
            return "Category: yes"
        if stage == "validation":
            return '{"choices": ["yes"]}'
        raise refusal

    with (
        patch.object(agent, "_call_llm", side_effect=call_stage),
        patch.object(agent, "_fix_json_response") as repair,
        patch(AGENT_LOGGER) as log,
    ):
        with pytest.raises(ValueError) as exc:
            agent.evaluate(PAYLOAD)

    assert exc.value is refusal
    repair.assert_not_called()
    log.exception.assert_not_called()


def test_refusal_in_json_repair_is_returned_not_logged_as_error(agent_transport):
    agent, _ = agent_transport
    refusal = ValueError("API call not allowed: insufficient_credits")

    def call_stage(*, stage, **kwargs):
        if stage == "planning":
            return "Check for an affirmative answer."
        if stage == "analysis":
            return "Category: yes"
        if stage == "validation":
            return "no json object here"
        assert stage == "json_repair"
        raise refusal

    with (
        patch.object(agent, "_call_llm", side_effect=call_stage),
        patch(AGENT_LOGGER) as log,
    ):
        with pytest.raises(ValueError) as exc:
            agent.evaluate(PAYLOAD)

    assert exc.value is refusal
    log.error.assert_not_called()


def test_validation_empty_on_every_retry_fails(agent_transport):
    agent, transport = agent_transport
    call_llm = agent._call_llm

    def call_stage(*, stage, **kwargs):
        if stage == "planning":
            return "Check for an affirmative answer."
        if stage == "analysis":
            return "Category: yes"
        return call_llm(stage=stage, **kwargs)

    transport.return_value = SimpleNamespace(choices=[])
    with patch.object(agent, "_call_llm", side_effect=call_stage):
        with pytest.raises(EmptyCompletionError):
            agent.evaluate(PAYLOAD)

    # The first validation call plus each retry, all on the same judge.
    models = [call.kwargs["model"] for call in transport.call_args_list]
    assert models == [agent.llm.model_name] * (1 + agent.EMPTY_RESPONSE_RETRIES)


def _turing_reply(content):
    return {"choices": [{"message": {"content": content}}]}


@pytest.mark.parametrize(
    ("code", "detail", "retry_after"),
    [
        ("RATE_LIMITED", "Managed AI rate limit exceeded", 15.0),
        ("SERVICE_ERROR", "Managed AI service error (504)", None),
    ],
)
def test_gateway_error_in_first_call_raises_upstream_unavailable(
    code, detail, retry_after
):
    from ee.licensing.activation_client import ManagedServiceError

    failure = ManagedServiceError(code, detail, retry_after=retry_after)
    with (
        patch(
            "ee.licensing.managed_ai.chat_completion", side_effect=failure
        ) as gateway,
        patch(AGENT_LOGGER) as log,
    ):
        agent = DeterministicAgent(model_name="turing_large")
        with pytest.raises(UpstreamUnavailableError) as exc:
            agent.evaluate(PAYLOAD)

    assert exc.value.retry_after == retry_after
    assert exc.value.__cause__ is failure
    assert gateway.call_count == 1
    log.error.assert_not_called()
    log.exception.assert_not_called()
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("deterministic_agent_upstream_unavailable",)
    assert log.warning.call_args.kwargs["code"] == code
    assert log.warning.call_args.kwargs["retry_after"] == retry_after


@pytest.mark.parametrize(
    ("code", "detail", "retry_after"),
    [
        ("RATE_LIMITED", "Managed AI rate limit exceeded", 12.0),
        ("SERVICE_ERROR", "Managed AI service error (503)", None),
    ],
)
def test_gateway_error_in_validation_retry_is_reraised_not_repaired(
    code, detail, retry_after
):
    from ee.licensing.activation_client import ManagedServiceError

    failure = ManagedServiceError(code, detail, retry_after=retry_after)
    responses = [
        _turing_reply("Check for an affirmative answer."),
        _turing_reply("Category: yes"),
        _turing_reply('{"choices": ["yes"]}'),
        failure,
    ]
    with (
        patch(
            "ee.licensing.managed_ai.chat_completion", side_effect=responses
        ) as gateway,
        patch(AGENT_LOGGER) as log,
    ):
        agent = DeterministicAgent(model_name="turing_large")
        with patch.object(agent, "_fix_json_response") as repair:
            with pytest.raises(UpstreamUnavailableError) as exc:
                agent.evaluate(PAYLOAD)

    assert exc.value.retry_after == retry_after
    assert exc.value.__cause__ is failure
    assert gateway.call_count == 4
    repair.assert_not_called()
    log.error.assert_not_called()
    log.exception.assert_not_called()
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("deterministic_agent_upstream_unavailable",)
    assert log.warning.call_args.kwargs["code"] == code
    assert log.warning.call_args.kwargs["retry_after"] == retry_after


@pytest.mark.parametrize(
    ("code", "detail", "retry_after"),
    [
        ("RATE_LIMITED", "Managed AI rate limit exceeded", 20.0),
        ("SERVICE_ERROR", "Managed AI service error (502)", None),
    ],
)
def test_gateway_error_in_json_repair_is_reraised_not_wrapped(
    code, detail, retry_after
):
    from ee.licensing.activation_client import ManagedServiceError

    failure = ManagedServiceError(code, detail, retry_after=retry_after)
    responses = [
        _turing_reply("Check for an affirmative answer."),
        _turing_reply("Category: yes"),
        _turing_reply("no json object here"),
        failure,
    ]
    with (
        patch(
            "ee.licensing.managed_ai.chat_completion", side_effect=responses
        ) as gateway,
        patch(AGENT_LOGGER) as log,
    ):
        agent = DeterministicAgent(model_name="turing_large")
        with pytest.raises(UpstreamUnavailableError) as exc:
            agent.evaluate(PAYLOAD)

    assert exc.value.retry_after == retry_after
    assert exc.value.__cause__ is failure
    assert gateway.call_count == 4
    log.error.assert_not_called()
    assert any(
        call.args == ("deterministic_agent_upstream_unavailable",)
        and call.kwargs["code"] == code
        and call.kwargs["retry_after"] == retry_after
        for call in log.warning.call_args_list
    )


def test_gateway_error_on_direct_llm_path_raises_upstream_unavailable(agent_transport):
    from ee.licensing.activation_client import ManagedServiceError

    agent, _ = agent_transport
    failure = ManagedServiceError(
        "RATE_LIMITED", "Managed AI rate limit exceeded", retry_after=7.0
    )
    with (
        patch.object(agent.llm, "_get_completion_content", side_effect=failure),
        patch(AGENT_LOGGER) as log,
    ):
        with pytest.raises(UpstreamUnavailableError) as exc:
            agent._call_llm(messages=MESSAGES, stage="planning")

    assert exc.value.retry_after == 7.0
    assert exc.value.__cause__ is failure
    log.error.assert_not_called()
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("deterministic_agent_upstream_unavailable",)

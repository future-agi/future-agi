"""Concrete adapters must distinguish local failures from attempted paid work."""

from unittest.mock import Mock

import pytest

from agentic_eval.core.embeddings import serving_client
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.function.wrapper import (
    RecallAtK,
    SemanticListContains,
)
from agentic_eval.core_evals.fi_evals.grounded.wrapper import AnswerSimilarity
from ee.evals.futureagi.eval_deterministic.evaluator import DeterministicEvaluator
from ee.evals.futureagi.eval_ranking.evaluator import RankingEvaluator
from ee.evals.llm.groundedness.evaluator import Groundedness


def test_local_function_and_comparator_errors_are_not_dispatches():
    recall = RecallAtK(k=1)
    with pytest.raises(ValueError, match="ground-truth"):
        recall._evaluate(reference=[], hypothesis=["a"])
    assert recall.paid_call_started is False

    similarity = AnswerSimilarity(comparator={"default": "CosineSimilarity"})
    with pytest.raises(ValueError, match="strings"):
        similarity._evaluate(response=42, expected_response="other")
    assert similarity.paid_call_started is False


def test_groundedness_prompt_failure_vs_completion_failure(monkeypatch):
    service = Mock()
    monkeypatch.setattr(
        "ee.evals.llm.llm_evaluator.OpenAiService", lambda **kw: service
    )
    evaluator = Groundedness()
    with pytest.raises(TypeError):
        evaluator._evaluate(context=[1], response="reply")
    assert evaluator.paid_call_started is False
    service.json_completion.assert_not_called()

    def timeout(**kwargs):
        assert evaluator.paid_call_started is True
        raise TimeoutError("completion attempted")

    service.json_completion.side_effect = timeout
    with pytest.raises(TimeoutError, match="completion attempted"):
        evaluator._evaluate(context=["document"], response="reply")


def test_ranking_rejects_single_context_before_any_paid_work(monkeypatch):
    monkeypatch.setattr(LLM, "_init_client", lambda self, *args, **kwargs: None)
    evaluator = RankingEvaluator()
    with pytest.raises(ValueError, match="At least two contexts"):
        evaluator._evaluate(input="q", context=["one"], criteria="relevance")
    assert evaluator.paid_call_started is False


def test_deterministic_rejects_empty_inputs_inside_the_agent(monkeypatch):
    monkeypatch.setattr(LLM, "_init_client", lambda self, *args, **kwargs: None)
    evaluator = DeterministicEvaluator(rule_prompt="test", choices=["pass"])
    with pytest.raises(ValueError):
        evaluator._evaluate()
    assert evaluator.paid_call_started is False


@pytest.mark.parametrize("family", ["ranking", "deterministic", "protect_flash_audio"])
def test_agent_model_dispatch_reaches_owning_evaluator(monkeypatch, family):
    from agentic_eval.core.llm import llm as llm_module
    from agentic_eval.core.utils.model_config import ModelConfigs

    # Stop at the first provider call, without retry/fallback swallowing it.
    class StopAtProvider(BaseException):
        pass

    monkeypatch.setattr(LLM, "_init_client", lambda self, api_key: None)
    monkeypatch.setattr(LLM, "_try_gateway_completion", lambda *args: None)
    monkeypatch.setattr(LLM, "_requires_managed_transport", lambda *args: False)
    provider = Mock(side_effect=StopAtProvider)
    monkeypatch.setattr(llm_module.litellm, "completion", provider)
    if family == "ranking":
        evaluator = RankingEvaluator()
        inputs = {"input": "q", "context": ["first", "second"], "criteria": "rank"}
    elif family == "protect_flash_audio":
        # Transcription dispatches before even constructing the scoring prompt.
        monkeypatch.setattr(llm_module.litellm, "transcription", provider)
        evaluator = DeterministicEvaluator(
            provider=ModelConfigs.PROTECT_FLASH.provider,
            input=["data:audio/wav;base64,AA=="],
            input_type=["audio"],
        )
        inputs = {}
    else:
        evaluator = DeterministicEvaluator(
            model=ModelConfigs.OPENAI_GPT_5_1.model_name,
            input=["answer"],
            input_type=["text"],
            rule_prompt="test",
            choices=["pass"],
        )
        inputs = {}
    with pytest.raises(StopAtProvider):
        evaluator.run(**inputs)
    provider.assert_called_once()
    assert evaluator.paid_call_started is True


@pytest.mark.parametrize("available", [False, True])
def test_semantic_function_marks_embedding_send_not_service_probe(
    monkeypatch, available
):
    evaluator = SemanticListContains()
    client = serving_client.ModelServingClient(base_url="http://unused.invalid")
    monkeypatch.setattr(serving_client, "get_serving_client", lambda: client)
    monkeypatch.setattr(serving_client, "serving_available", lambda url: available)

    def timeout(*args, **kwargs):
        assert evaluator.paid_call_started is True
        raise TimeoutError("embedding timed out")

    send = Mock(side_effect=timeout)
    monkeypatch.setattr(client, "_send", send)
    with pytest.raises(ValueError):
        evaluator._evaluate(output="first", expected="second")
    assert send.call_count == int(available)
    assert evaluator.paid_call_started is available

"""An input that the criteria need and that was never sent gets no verdict.

Real templates, evaluator and loops; only the model's replies are scripted. A job that
forgets to send the answer must not turn its CI gate green. An answer that was sent
and is empty is another thing: that is an agent that said nothing, and a v2 judge
judges it.
"""

import json
import uuid

import pytest

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from ee.agent_runtime.tests.fake_engine import installed
from ee.falcon_ai.llm_client import FalconLLMClient
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.tests.test_evaluations import (  # noqa: F401 -- fixture
    standalone_billing_unavailable,
)
from sdk.utils.evaluations import StandaloneEvaluationError, _run_eval
from tfc.temporal.evaluations import activities

pytestmark = pytest.mark.integration

ENGINES = ("python", "python_v2", "omega")


@pytest.fixture
def requests(monkeypatch):
    """Every request that the judge's model was sent. It always passes."""
    sent = []

    async def upstream(client, messages, tools=None, *, tool_choice=None):
        sent.append(json.dumps(messages))
        text = '{"explanation": "No insult.", "result": "Pass"}'
        yield {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}
        yield {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}

    monkeypatch.setattr(FalconLLMClient, "stream_completion", upstream)
    return sent


@pytest.fixture
def loop(settings):
    def use(name):
        settings.AGENT_ENGINE_ORGS = ""
        settings.AGENT_ENGINE_EVAL = name

    with installed():
        yield use


@pytest.fixture
def no_insult(organization, workspace):
    def make(**config):
        return EvalTemplate.objects.create(
            name=f"no-insult-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            owner="user",
            eval_type="agent",
            model="turing_large",
            config={
                "eval_type_id": "AgentEvaluator",
                "custom_eval": True,
                "output": "Pass/Fail",
                "rule_prompt": "Question: {{question}} Answer: {{answer}} "
                "Return Fail if the answer holds an insult, otherwise Pass.",
                "required_keys": ["question", "answer"],
                "model": "turing_large",
                **config,
            },
        )

    return make


@pytest.fixture
def llm_no_insult(no_insult, monkeypatch):
    """The same eval with an LLM judge. Nothing may ask its model."""
    from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator import evaluator

    def call(*args, **kwargs):
        raise AssertionError("the judge was asked")

    monkeypatch.setattr(evaluator.CustomPromptEvaluator, "call_llm", call)
    monkeypatch.setattr(
        evaluator.CustomPromptEvaluator, "_init_client", lambda *args: None
    )
    template = no_insult(eval_type_id="CustomPromptEvaluator")
    template.eval_type = "llm"
    template.save()
    return template


@pytest.fixture
def evaluate(user, workspace, standalone_billing_unavailable):  # noqa: F811
    """What a synchronous SDK call runs."""

    def run(template, **inputs):
        return _run_eval(template, inputs, "turing_large", user, workspace)

    return run


@pytest.mark.django_db
@pytest.mark.parametrize("name", ENGINES)
def test_the_sdk_refuses_an_eval_without_the_answer(
    name,
    loop,
    requests,
    no_insult,
    evaluate,
):
    loop(name)

    with pytest.raises(StandaloneEvaluationError, match="for eval: answer."):
        evaluate(no_insult(), question="Where is my parcel?")

    assert requests == []


@pytest.mark.django_db
@pytest.mark.parametrize("name", ENGINES)
def test_a_background_run_of_a_gate_fails_without_the_answer(
    name,
    loop,
    requests,
    no_insult,
    monkeypatch,
    user,
    organization,
    workspace,
    standalone_billing_unavailable,  # noqa: F811
):
    """What the CI route and an asynchronous SDK call run."""
    loop(name)
    monkeypatch.setattr(activities, "close_old_connections", lambda: None)
    row = Evaluation.objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        eval_template=no_insult(),
        model_name="turing_large",
        input_data={"question": "Where is my parcel?"},
        eval_config={},
        status=StatusChoices.PENDING,
    )

    activities._run_single_evaluation_sync(str(row.id))

    row.refresh_from_db()
    assert row.status == StatusChoices.FAILED, row.value
    assert "Missing required input(s) for eval: answer." in row.error_message
    assert requests == []


@pytest.mark.django_db
@pytest.mark.parametrize("name", ENGINES[1:])
def test_an_answer_that_was_sent_empty_is_judged(
    name,
    loop,
    requests,
    no_insult,
    evaluate,
):
    loop(name)

    result = evaluate(no_insult(), question="Where is it?", answer="")

    assert result["value"] == "Passed"
    assert len(requests) == 1 and "Answer: (empty)" in requests[0]


@pytest.mark.django_db
@pytest.mark.parametrize("name", ENGINES)
def test_an_optional_answer_may_be_left_out(
    name,
    loop,
    requests,
    no_insult,
    evaluate,
):
    loop(name)
    template = no_insult(optional_keys=["answer"])

    result = evaluate(template, question="Where is my parcel?")

    assert result["value"] == "Passed"
    assert len(requests) == 1 and "(not provided)" in requests[0]


@pytest.mark.django_db
def test_an_llm_judge_is_not_asked_without_the_answer_either(llm_no_insult, evaluate):
    with pytest.raises(StandaloneEvaluationError, match="for eval: answer."):
        evaluate(llm_no_insult, question="Where is my parcel?")

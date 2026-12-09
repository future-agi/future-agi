"""Per-row token, message and price limits act on the row's model calls.

The prompt row runs through provider_policy.prompt_response on the row's own
provider key, with a real row budget. Each model call goes through
model_endpoints.guarded_completion, as the chat executor sends it; litellm is
a stub that records what it was sent and reports the usage of its reply.
"""

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest

from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.experiment_row_budget import ExperimentRowBudget
from model_hub.models.experiments import ExperimentsTable
from model_hub.services import credit_ledger_port as cl
from model_hub.services import experiment_row_budget as budgets
from model_hub.utils import model_endpoints

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _meter_safety(monkeypatch):
    monkeypatch.setattr(cl, "estimate_call_cost", lambda *a, **kw: Decimal("0.10"))
    monkeypatch.setattr(cl, "_sleep", lambda _delay: None)
    cl.reset_meter_safety()
    yield
    cl.reset_meter_safety()


@pytest.fixture
def world(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="Row limits", organization=organization, workspace=workspace, user=user
    )
    experiment = ExperimentsTable.objects.create(
        name="Row limits", dataset=dataset, snapshot_dataset=dataset, user=user
    )
    row = Row.objects.create(dataset=dataset, order=0)
    return experiment, row


@pytest.fixture
def row_with_limits(world, monkeypatch):
    experiment, row = world

    def make(limits):
        budget = ExperimentRowBudget.objects.create(
            experiment=experiment,
            row=row,
            variant=f"prompt:{uuid.uuid4()}",
            limits=limits,
        )
        monkeypatch.setattr(budgets, "budget_for_prompt", lambda *a, **k: budget)
        return budget

    return make


@pytest.fixture
def provider(monkeypatch):
    """litellm stub: records each request and replies with the next usage."""
    sent = []
    usages = []

    def completion(**kwargs):
        sent.append(kwargs)
        usage = (
            usages.pop(0) if usages else {"prompt_tokens": 5, "completion_tokens": 5}
        )
        return {
            "choices": [{"message": {"content": f"reply-{len(sent)}"}}],
            "usage": usage,
        }

    monkeypatch.setattr("litellm.completion", completion)
    return SimpleNamespace(sent=sent, usages=usages)


def _own_key(**_kwargs):
    return cl.PayerRoute.byok(provider="openai")


def _run_prompt(conversations, max_tokens=None):
    """One model call per conversation, as a chat executor's tool loop makes."""

    def litellm_response():
        reply = None
        for messages in conversations:
            reply = model_endpoints.guarded_completion(
                model="gpt-4o",
                messages=messages,
                max_tokens=max_tokens,
                drop_params=True,
            )
        return reply["choices"][0]["message"]["content"], {
            "data": {"response": "answer"},
            "metadata": {"usage": reply["usage"]},
        }

    return SimpleNamespace(
        model="gpt-4o",
        messages=conversations[0],
        max_tokens=max_tokens,
        litellm_response=litellm_response,
    )


def _respond(run_prompt, experiment):
    from tfc.temporal.experiments.provider_policy import prompt_response

    with cl.use_credit_ledger(cl.MockCreditLedger()), cl.use_route_resolver(_own_key):
        return prompt_response(run_prompt, experiment, uuid.uuid4(), uuid.uuid4())


ASK = [{"role": "user", "content": "Answer briefly."}]


def test_token_limit_caps_the_reply_sent_to_the_model(world, row_with_limits, provider):
    experiment, _ = world
    budget = row_with_limits({"tokens": 400})

    response, info = _respond(_run_prompt([ASK], max_tokens=4000), experiment)

    assert response == "reply-1"
    assert len(provider.sent) == 1
    # The model is asked for no more reply than the row has left.
    assert 0 < provider.sent[0]["max_tokens"] < 400
    budget.refresh_from_db()
    assert budget.usage["tokens"] == 10
    assert info["execution_usage"]["tokens"] == 10


def test_row_over_its_token_limit_stops_with_an_error(world, row_with_limits, provider):
    experiment, _ = world
    budget = row_with_limits({"tokens": 400})
    # The provider reports more than the row allows.
    provider.usages.append({"prompt_tokens": 300, "completion_tokens": 200})

    with pytest.raises(ValueError, match="tokens limit"):
        _respond(_run_prompt([ASK, ASK]), experiment)

    # The second call is never sent.
    assert len(provider.sent) == 1
    budget.refresh_from_db()
    assert budget.exhausted is True


def test_row_over_its_message_limit_stops_before_the_call(
    world, row_with_limits, provider
):
    experiment, _ = world
    row_with_limits({"messages": 2})
    conversation = ASK + [
        {"role": "assistant", "content": "Sure."},
        {"role": "user", "content": "Go on."},
    ]

    with pytest.raises(ValueError, match="messages limit"):
        _respond(_run_prompt([conversation]), experiment)

    assert provider.sent == []


def test_conversation_that_grows_past_the_message_limit_stops(
    world, row_with_limits, provider
):
    experiment, _ = world
    row_with_limits({"messages": 3})
    follow_up = ASK + [
        {"role": "assistant", "content": "reply-1"},
        {"role": "user", "content": "Go on."},
    ]

    with pytest.raises(ValueError, match="messages limit"):
        _respond(_run_prompt([ASK, follow_up]), experiment)

    assert len(provider.sent) == 1


def test_running_price_figure_over_the_limit_stops_the_row(
    world, row_with_limits, provider, monkeypatch
):
    experiment, _ = world
    # Ten dollars per million tokens, in and out: $0.00001 a token.
    monkeypatch.setattr(budgets, "_rates", lambda _: (Decimal("10"), Decimal("10")))
    budget = row_with_limits({"cost_usd": 0.003})
    provider.usages.append({"prompt_tokens": 100, "completion_tokens": 150})

    with pytest.raises(ValueError, match="cost_usd limit"):
        _respond(_run_prompt([ASK, ASK]), experiment)

    assert len(provider.sent) == 1
    # The first reply was capped to the price the row had left.
    assert provider.sent[0]["max_tokens"] < 300
    budget.refresh_from_db()
    assert Decimal(budget.usage["cost_usd"]) == Decimal("0.0025")


def test_row_within_all_limits_returns_its_answer(
    world, row_with_limits, provider, monkeypatch
):
    experiment, _ = world
    monkeypatch.setattr(budgets, "_rates", lambda _: (Decimal("1"), Decimal("1")))
    limits = {"tokens": 5000, "messages": 10, "cost_usd": 1, "timeout_s": 60}
    row_with_limits(limits)

    response, info = _respond(_run_prompt([ASK, ASK]), experiment)

    assert response == "reply-2"
    assert len(provider.sent) == 2
    assert info["execution_limits"] == limits
    assert info["execution_usage"]["messages"] == 4
    assert info["execution_usage"]["tokens"] == 20


def test_streaming_call_with_limits_is_refused_before_it_is_sent(
    world, row_with_limits, provider
):
    from tfc.temporal.experiments.provider_policy import budget_context

    budget = row_with_limits({"tokens": 400})
    with budget_context(budget), pytest.raises(ValueError, match="Per-row limits"):
        model_endpoints.guarded_completion(model="gpt-4o", messages=ASK, stream=True)
    assert provider.sent == []


def test_custom_endpoint_model_with_limits_is_refused(world, row_with_limits):
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
        LLMHandler,
    )
    from tfc.temporal.experiments.provider_policy import budget_context

    budget = row_with_limits({"tokens": 400})
    handler = LLMHandler.__new__(LLMHandler)
    handler.context = SimpleNamespace(model="my-endpoint")
    handler.logger = SimpleNamespace(info=lambda *a, **k: None)
    with budget_context(budget), pytest.raises(ValueError, match="Per-row limits"):
        handler._execute_custom_model({"custom_llm_provider": "custom"}, 0.0)

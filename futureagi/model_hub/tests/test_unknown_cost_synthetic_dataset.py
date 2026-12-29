"""Synthetic dataset generation on a model with no known price is flagged.

A model with no price reports ``total_cost: None`` and ``pricing_source:
"unknown"``. ``create_synthetic_dataset`` read that as 0 and sent a usage event
with nothing to show the price was a guess. Like the eval readers it must still
bill 0, keep the amount in ``raw_cost_usd`` and add ``pricing_source:
"unknown"`` to the event, with the billing helper's log line written.
"""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from agentic_eval.core_evals.fi_utils import token_count_helper
from agentic_eval.core_evals.fi_utils.token_count_helper import usage_cost
from evaluations.tests.activity_usage_support import ids_by_run
from model_hub.models.choices import DatasetSourceChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tasks import develop_dataset as task_module
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = pytest.mark.django_db

UNKNOWN = {
    "total_cost": None,
    "prompt_cost": None,
    "completion_cost": None,
    "pricing_source": "unknown",
}
PRICED = {"total_cost": 0.01, "prompt_cost": 0.004, "completion_cost": 0.006}


@pytest.fixture
def llm_cost():
    """The cost the stubbed generation model reports; a test sets ``value``."""
    return SimpleNamespace(value=dict(PRICED))


@pytest.fixture
def agent_cost():
    """The cost on the agent itself, when it has one; ``value`` None means none."""
    return SimpleNamespace(value=None)


@pytest.fixture
def usage_events(monkeypatch, llm_cost, agent_cost):
    """Record the emitted events; the agent and the usage services are stubs."""
    events = []

    def stub_module(name, **attrs):
        module = ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)

    class FakeAgent:
        def __init__(self, **kwargs):
            self.llm = SimpleNamespace(cost=llm_cost.value, token_usage={})
            if agent_cost.value is not None:
                self.cost = agent_cost.value

        def generate_and_validate(self, payload):
            return pd.DataFrame({"input": ["hello"]})

        def should_continue(self):
            return True

        def update_current_creation(self, percent):
            return None

    stub_module(
        "ee.usage.schemas.event_types",
        BillingEventType=SimpleNamespace(SYNTHETIC_DATA_GENERATION="synthetic"),
    )
    stub_module("ee.usage.schemas.events", UsageEvent=dict)
    stub_module("ee.usage.services.emitter", emit=events.append)
    stub_module(
        "ee.usage.services.config",
        BillingConfig=SimpleNamespace(
            get=lambda: SimpleNamespace(
                calculate_ai_credits=lambda amount: float(amount) * 100
            )
        ),
    )
    stub_module(
        "ee.usage.services.metering",
        check_usage=lambda *args: SimpleNamespace(allowed=True),
    )
    stub_module("ee.usage.utils.event_properties", llm_usage_properties=lambda o: {})
    monkeypatch.setattr(task_module, "SyntheticDataAgent", FakeAgent)
    monkeypatch.setattr(task_module, "SyntheticTaskManager", MagicMock())
    monkeypatch.setattr(
        task_module,
        "EvalRecommender",
        lambda **kwargs: SimpleNamespace(recommend_evals=lambda: {}),
    )
    monkeypatch.setattr(task_module, "count_text_tokens", lambda text: 1)
    monkeypatch.setattr(
        task_module,
        "log_and_deduct_cost_for_api_request",
        lambda *args, **kwargs: SimpleNamespace(
            status=APICallStatusChoices.PROCESSING.value, save=lambda **kw: None
        ),
    )
    return events


def _synthetic_dataset(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Synthetic",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        dataset=dataset,
        name="input",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(column.id)]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=column, row=row, value="")
    return dataset


def _run_create_synthetic_dataset(organization, workspace, user, dataset=None):
    dataset = dataset or _synthetic_dataset(organization, workspace, user)
    task_module.create_synthetic_dataset._original_func(
        validated_data={
            "dataset": {
                "name": "Synthetic",
                "description": "Delivery questions",
                "objective": "Test",
                "patterns": "",
            },
            "columns": [
                {"name": "input", "data_type": "text", "description": "A question"}
            ],
            "num_rows": 1,
        },
        dataset_id=str(dataset.id),
        organization_id=str(organization.id),
        creating_synthetic_dataset=True,
        request_uuid="request-1",
    )


def test_an_unknown_price_is_flagged_on_the_usage_event(
    usage_events, llm_cost, organization, workspace, user
):
    llm_cost.value = dict(UNKNOWN)
    _run_create_synthetic_dataset(organization, workspace, user)
    (event,) = usage_events
    assert event["amount"] == 0
    assert float(event["properties"]["raw_cost_usd"]) == 0
    assert event["properties"]["pricing_source"] == "unknown"


def test_the_amount_comes_from_the_billing_helper_so_its_log_line_is_written(
    usage_events, llm_cost, organization, workspace, user
):
    llm_cost.value = dict(UNKNOWN)
    with patch.object(token_count_helper, "logger") as logger:
        _run_create_synthetic_dataset(organization, workspace, user)
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[0] == "eval_cost_unknown"
    assert logger.warning.call_args.kwargs["pricing_source"] == "unknown"
    assert logger.warning.call_args.kwargs["source"] == "synthetic_dataset"


def test_a_known_price_is_billed_and_not_flagged(
    usage_events, llm_cost, organization, workspace, user
):
    _run_create_synthetic_dataset(organization, workspace, user)
    (event,) = usage_events
    assert event["amount"] == pytest.approx(1.0)
    assert float(event["properties"]["raw_cost_usd"]) == pytest.approx(0.01)
    assert "pricing_source" not in event["properties"]


def test_a_run_with_no_cost_at_all_is_not_flagged(
    usage_events, llm_cost, organization, workspace, user
):
    llm_cost.value = {}
    _run_create_synthetic_dataset(organization, workspace, user)
    (event,) = usage_events
    assert event["amount"] == 0
    assert "pricing_source" not in event["properties"]


def test_an_unknown_agent_cost_is_not_replaced_by_the_models_cost(
    usage_events, llm_cost, agent_cost, organization, workspace, user
):
    """The reader falls back to the model's cost only when the agent has none;
    an agent cost that says the price is unknown is an answer, not a gap."""
    agent_cost.value = dict(UNKNOWN)
    llm_cost.value = dict(PRICED)
    _run_create_synthetic_dataset(organization, workspace, user)
    (event,) = usage_events
    assert event["amount"] == 0
    assert event["properties"]["pricing_source"] == "unknown"


def test_a_priced_model_cost_is_used_when_the_agent_has_no_cost(
    usage_events, llm_cost, agent_cost, organization, workspace, user
):
    llm_cost.value = dict(PRICED)
    _run_create_synthetic_dataset(organization, workspace, user)
    (event,) = usage_events
    assert event["amount"] == pytest.approx(1.0)
    assert "pricing_source" not in event["properties"]


def test_the_public_helper_flags_only_a_cost_that_is_unknown():
    assert usage_cost(dict(UNKNOWN)) == (0, {"pricing_source": "unknown"})
    assert usage_cost(dict(PRICED)) == (0.01, {})
    assert usage_cost({}) == (0, {})
    assert usage_cost(None) == (0, {})
    assert usage_cost({"total_cost": None}) == (0, {})


@pytest.fixture
def event_id_of_a_step():
    """Read before ``usage_events`` puts its stubs in place."""
    from ee.usage.schemas.events import stable_evaluation_event_id

    return stable_evaluation_event_id


@pytest.mark.requires_ee
def test_the_usage_event_keeps_its_id_when_the_task_runs_again(
    event_id_of_a_step, usage_events, organization, workspace, user
):
    stub = sys.modules["ee.usage.schemas.events"]
    stub.stable_evaluation_event_id = event_id_of_a_step
    dataset = _synthetic_dataset(organization, workspace, user)
    ids = ids_by_run(
        lambda: _run_create_synthetic_dataset(organization, workspace, user, dataset),
        usage_events,
    )
    assert ids.first_try == ids.second_try
    every = ids.first_try | ids.scheduled_once_more | ids.new_run
    assert None not in every and len(every) == 3
    assert ids.outside == {None}

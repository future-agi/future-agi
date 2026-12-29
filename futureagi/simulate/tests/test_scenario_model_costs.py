"""One scenario event bills every model call that made the scenario.

The scenario agent, the graph generator, the row agent and the LLM accounting
are the real ones. Only the provider's answer is made up, and for script
scenarios the many-step row generation is one call per batch.
"""

import json
import threading
from types import SimpleNamespace

import pandas as pd
import pytest

from agentic_eval.core.llm import llm as llm_module
from model_hub.models.choices import DatasetSourceChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import AgentDefinition, Scenarios
from simulate.models.simulator_agent import SimulatorAgent
from tfc.temporal.simulate import activities

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_ee,
    # The pool threads read and write rows on their own connections.
    pytest.mark.django_db(transaction=True),
]

UNKNOWN = {
    "total_cost": None,
    "prompt_cost": None,
    "completion_cost": None,
    "pricing_source": "unknown",
}
# The prompt tokens of one call, which also tell the calls apart when priced.
GRAPH, BRANCH, CASES, CATEGORY, ROW = 40_000, 3_000, 90_000, 2_000, 7_000


def _node(name, *, start=False):
    return {
        "name": name,
        "type": "conversation",
        "isStart": start,
        "prompt": f"Prompt of {name}",
        "metadata": {"position": {"x": 0, "y": 0}},
    }


GRAPH_ANSWER = json.dumps(
    {
        "name": "Deliveries",
        "nodes": [_node("start", start=True), _node("booked"), _node("cancelled")],
        "edges": [
            {
                "from": "start",
                "to": end,
                "condition": {"type": "ai", "prompt": f"User is {end}"},
            }
            for end in ("booked", "cancelled")
        ],
    }
)
ROW_ANSWER = json.dumps({"persona": {}, "situation": "asks", "outcome": "done"})


@pytest.fixture
def model(monkeypatch):
    """Answers for the provider: the calls made, and which have no price."""
    state = SimpleNamespace(calls=[], unpriced=set(), dollars=0.0)
    lock = threading.Lock()
    real_price = llm_module.calculate_total_cost

    def price(model_name, tokens, **kwargs):
        if tokens["prompt_tokens"] in state.unpriced:
            return dict(UNKNOWN)
        cost = real_price(model_name, tokens, **kwargs)
        assert cost["total_cost"] > 0
        with lock:
            state.dollars += cost["total_cost"]
        return cost

    def answer(llm, prompt_tokens, text):
        with lock:
            state.calls.append(prompt_tokens)
        llm._record_call(
            SimpleNamespace(
                usage=SimpleNamespace(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=100,
                    total_tokens=prompt_tokens + 100,
                ),
                _hidden_params={},
            )
        )
        return text

    def complete(self, messages, *args, **kwargs):
        prompt = str(messages)
        if "Agent Details" in prompt:
            return answer(self, GRAPH, GRAPH_ANSWER)
        if "filters items based on instructions" in prompt:
            return answer(self, BRANCH, "[0, 1]")
        if "categor" in prompt.lower():
            return answer(self, CATEGORY, "a category")
        return answer(self, BRANCH, "a description")

    async def complete_async(self, messages, *args, **kwargs):
        if kwargs.get("response_format"):
            return answer(self, ROW, ROW_ANSWER)
        return answer(self, CATEGORY, "a category")

    # The platform's own Vertex models, as in production; nothing is read or sent.
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/fake-gcp-sa.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setattr(llm_module.LLM, "_init_client", lambda self, api_key: None)
    monkeypatch.setattr(llm_module, "calculate_total_cost", price)
    monkeypatch.setattr(llm_module.LLM, "_get_completion_content", complete)
    monkeypatch.setattr(llm_module.LLM, "_get_completion_content_async", complete_async)

    from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (
        SyntheticDataAgent,
    )

    async def generate(self, payload, branch_metadatas=None, **kwargs):
        answer(self.llm, CASES, "")
        return pd.DataFrame(
            [
                {
                    "persona": {},
                    "situation": "asks",
                    "outcome": "done",
                    "branch_name": branch_metadatas[0]["branch_name"],
                }
            ]
            * payload["batch_size"]
        )

    monkeypatch.setattr(SyntheticDataAgent, "_generate_and_validate_async", generate)
    return state


@pytest.fixture
def events(monkeypatch):
    sent = []
    allowed = SimpleNamespace(allowed=True, reason=None)
    monkeypatch.setattr("ee.usage.services.emitter.emit", sent.append)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage", lambda *a, **k: allowed
    )
    monkeypatch.setattr(
        activities, "check_synthetic_data_usage", lambda *a, **k: allowed
    )
    monkeypatch.setattr(
        "ee.agenthub.scenario_graph.graph_generator.fetch_script",
        lambda *a, **k: "Greet the caller, then book or cancel.",
    )
    return sent


@pytest.fixture
def agent_definition(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Books deliveries",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def run_script(organization, workspace, agent_definition):
    def run():
        scenario = Scenarios.objects.create(
            name="Script scenario",
            source="Processing...",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
            agent_definition=agent_definition,
            status="Processing",
        )
        return activities._create_script_scenario_sync(
            str(scenario.id),
            {
                "agent_definition_id": str(agent_definition.id),
                "script_url": "https://example.com/script.txt",
                "no_of_rows": 6,
            },
        )

    return run


@pytest.fixture
def run_dataset(organization, workspace, user, agent_definition):
    def run():
        dataset = Dataset.no_workspace_objects.create(
            name="Source",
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
        for order in range(4):
            row = Row.objects.create(dataset=dataset, order=order)
            Cell.objects.create(dataset=dataset, column=column, row=row, value="x")
        scenario = Scenarios.objects.create(
            name="Dataset scenario",
            source="src",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            source_type="agent_definition",
            organization=organization,
            workspace=workspace,
            simulator_agent=SimulatorAgent.objects.create(
                name="sa", prompt="p", organization=organization, workspace=workspace
            ),
            agent_definition=agent_definition,
            status="Processing",
        )
        return activities._create_dataset_scenario_sync(
            str(user.id),
            str(scenario.id),
            {"dataset_id": str(dataset.id), "source_type": "agent_definition"},
        )

    return run


def _credits(dollars):
    from ee.usage.services.config import BillingConfig

    return BillingConfig.get().calculate_ai_credits(dollars)


def _assert_bills_every_call(event, model):
    assert event.amount == pytest.approx(_credits(model.dollars))
    assert event.amount > 1  # more than the flat credit of a cost of 0
    assert float(event.properties["raw_cost_usd"]) == pytest.approx(model.dollars)
    assert event.properties["prompt_tokens"] == sum(model.calls)
    assert event.properties["completion_tokens"] == 100 * len(model.calls)


def test_a_script_scenario_bills_its_graph_cases_and_branch_calls(
    run_script, model, events
):
    result = run_script()
    assert result["status"] == "COMPLETED", result
    assert sorted(model.calls) == sorted(
        [GRAPH] + 2 * [BRANCH] + 2 * [CASES] + 2 * [CATEGORY]
    )
    (event,) = events
    _assert_bills_every_call(event, model)
    assert "pricing_source" not in event.properties
    assert "unpriced_parts" not in event.properties


def test_a_script_scenario_bills_the_calls_of_its_per_intent_agents(
    run_script, model, events, monkeypatch
):
    from ee.agenthub.scenario_graph.enhanced_scenarios_agent import (
        EnhancedScenariosAgent,
    )

    run = EnhancedScenariosAgent.run
    monkeypatch.setattr(
        EnhancedScenariosAgent,
        "run",
        lambda self, **kwargs: run(
            self, intent_dict={"a": "book", "b": "cancel", "c": "ask"}, **kwargs
        ),
    )
    result = run_script()
    assert result["status"] == "COMPLETED", result
    # Three agent copies: two descriptions and a filter call, two batches and
    # two categories each.
    assert sorted(model.calls) == sorted(
        [GRAPH] + 9 * [BRANCH] + 6 * [CASES] + 6 * [CATEGORY]
    )
    (event,) = events
    _assert_bills_every_call(event, model)


def test_a_dataset_scenario_bills_its_graph_rows_and_categories(
    run_dataset, model, events
):
    result = run_dataset()
    assert result["status"] == "COMPLETED", result
    assert sorted(model.calls) == sorted([GRAPH] + 4 * [ROW] + 2 * [CATEGORY])
    (event,) = events
    _assert_bills_every_call(event, model)
    assert "pricing_source" not in event.properties


@pytest.mark.parametrize(
    ("runner", "unpriced", "part"),
    [
        ("run_script", CASES, "cases"),
        ("run_script", GRAPH, "graph"),
        ("run_dataset", ROW, "rows"),
        ("run_dataset", GRAPH, "graph"),
    ],
)
def test_a_part_without_a_price_does_not_drop_the_known_parts(
    runner, unpriced, part, request, model, events
):
    # Older plans count 0 credits for an event with pricing_source unknown.
    model.unpriced = {unpriced}
    result = request.getfixturevalue(runner)()
    assert result["status"] == "COMPLETED", result
    (event,) = events
    assert model.dollars > 0
    assert event.amount == pytest.approx(_credits(model.dollars))
    assert "pricing_source" not in event.properties
    assert event.properties["unpriced_parts"] == part


@pytest.mark.parametrize("runner", ["run_script", "run_dataset"])
def test_a_scenario_without_any_known_price_keeps_the_unknown_flag(
    runner, request, model, events
):
    model.unpriced = {GRAPH, BRANCH, CASES, CATEGORY, ROW}
    result = request.getfixturevalue(runner)()
    assert result["status"] == "COMPLETED", result
    (event,) = events
    assert event.amount == 1
    assert event.properties["pricing_source"] == "unknown"
    assert "unpriced_parts" not in event.properties


def _describe_branch():
    result = activities._process_single_branch_sync(
        {"path": ["start", "booked"], "start_node": "start", "end_node": "booked"},
        "00000000-0000-0000-0000-000000000000",
        {"organization_id": "org-1", "agent_definition_id": "agent-1"},
        "voice",
    )
    assert result["status"] == "COMPLETED", result
    return result["branch_metadata"]["description"]


def test_a_branch_description_that_failed_is_not_billed(model, events, monkeypatch):
    def unavailable(self, messages, *args, **kwargs):
        raise RuntimeError("provider unavailable")

    with monkeypatch.context() as outage:
        outage.setattr(llm_module.LLM, "_get_completion_content", unavailable)
        assert _describe_branch() == "conversation ending at booked"
    assert events == []

    assert _describe_branch() == "a description"
    (event,) = events
    assert event.amount == pytest.approx(_credits(model.dollars))


def test_an_answered_branch_description_without_a_price_keeps_its_event(model, events):
    model.unpriced = {BRANCH}
    assert _describe_branch() == "a description"
    (event,) = events
    assert event.amount == 1
    assert event.properties["pricing_source"] == "unknown"

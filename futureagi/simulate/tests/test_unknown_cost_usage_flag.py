"""A generation job on a model with no known price is flagged, not silently free.

A model with no price reports ``total_cost: None`` and ``pricing_source:
"unknown"``. Every simulate generation reader used to read that as 0 and send
a usage event with nothing to show the price was a guess. Like the eval
readers, each must still bill 0 for it, keep the amount in ``raw_cost_usd``
and add ``pricing_source: "unknown"`` to the event. The amount comes from
``known_total_cost``, so its log line is written for these readers too.
"""

import ast
import asyncio
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
from django.core.cache import cache
from temporalio.testing import ActivityEnvironment

from agentic_eval.core_evals.fi_utils import token_count_helper
from agentic_eval.core_evals.fi_utils.token_count_helper import cost_is_unknown
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import AgentDefinition, Scenarios
from simulate.models.scenario_graph import ScenarioGraph
from simulate.models.simulator_agent import SimulatorAgent
from simulate.services.branch_deviation_analyzer import BranchDeviationAnalyzer
from tfc.temporal.simulate import activities
from tfc.temporal.simulate.types import (
    ExtractIntentsInput,
    GenerateColumnDataInput,
    GenerateSyntheticDataInput,
)

# The dataset reader reads and writes real rows, so every test here has a
# database; asking for it per test from inside the runner did not set it up.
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
def scenario_rows():
    """The row the stubbed scenario and graph lookups return; the dataset
    reader swaps in a real one."""
    return SimpleNamespace(
        row=SimpleNamespace(
            id="scenario-1",
            name="Scenario",
            description="A scenario",
            organization=SimpleNamespace(id="org-1"),
            workspace=None,
            workspace_id="ws-1",
            scenario=SimpleNamespace(workspace_id="ws-1"),
            prompt_template=None,
            prompt_version=None,
            metadata={},
            source="",
            status=None,
            dataset=None,
            save=lambda *args, **kwargs: None,
        )
    )


@pytest.fixture
def usage_events(monkeypatch, settings, llm_cost, scenario_rows):
    """Record emitted events without importing generation or usage services."""
    events = []
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "unknown-cost-usage-flag",
        }
    }
    cache.clear()

    def stub_module(name, **attrs):
        module = ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)

    async def categorise(messages):
        return "a category"

    def llm():
        return SimpleNamespace(
            cost=llm_cost.value,
            token_usage={},
            _get_completion_content_async=categorise,
        )

    class FakeSyntheticDataAgent:
        def __init__(self, *args, **kwargs):
            self.llm = llm()

        async def generate_column_data(self, payload, **kwargs):
            return pd.DataFrame(
                {"persona": [{}], "situation": ["asks"], "outcome": ["done"]}
            )

        def generate_and_validate(self, payload, **kwargs):
            return pd.DataFrame({"a": ["x"]})

    class FakeScenariosAgent:
        mode = "voice"

        def __init__(self, *args, **kwargs):
            self.llm = llm()

        def model_costs(self):
            return [("cases", llm_cost.value, {})]

        @classmethod
        def from_serialized_agent_definition(cls, *args, **kwargs):
            return cls()

        def run(self, **kwargs):
            return None, SimpleNamespace(id="dataset-1")

        def serialize_agent_definition(self):
            return {}

        def process_branches(self, **kwargs):
            return [], {}

        def generate_cases_for_single_intent(self, **kwargs):
            return []

    stub_module(
        "ee.agenthub.synthetic_data_agent.synthetic_data_agent",
        SyntheticDataAgent=FakeSyntheticDataAgent,
    )
    stub_module(
        "ee.agenthub.scenario_graph.enhanced_scenarios_agent",
        EnhancedScenariosAgent=FakeScenariosAgent,
    )

    class FakeGraphGenerator:
        def __init__(self, *args, **kwargs):
            self.sda = SimpleNamespace(llm=llm())

        def generate_graph(self, **kwargs):
            return SimpleNamespace(id="graph-1")

        def get_branches(self, **kwargs):
            return [{"start_node": "s", "end_node": "e"}]

        def get_branch_with_messages_and_prompts(self, branch, graph_id):
            return branch

    stub_module(
        "ee.agenthub.scenario_graph.graph_generator",
        ConversationGraphGenerator=FakeGraphGenerator,
    )
    stub_module(
        "ee.agenthub.scenario_graph.services.branch_metadata",
        create_branch_metadata_dict=lambda branch: ({}, dict(llm_cost.value)),
    )
    stub_module(
        "ee.agenthub.scenario_graph.prompt",
        USER_INTENT_PROMPT="{transcript}",
        UNIFIED_CATEGORY_PROMPT="{branch}: {situations}",
    )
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
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr("agentic_eval.core.llm.llm.LLM", lambda **kwargs: llm())
    monkeypatch.setattr(activities, "LLM", lambda **kwargs: llm())
    monkeypatch.setattr(
        "simulate.views.scenarios.convert_personas_to_property_list", lambda ids: []
    )
    monkeypatch.setattr(
        AgentDefinition.no_workspace_objects,
        "get",
        lambda **kwargs: SimpleNamespace(
            id="agent-1",
            agent_name="Agent",
            description="Books deliveries",
            agent_type="voice",
            languages=["en"],
            language="en",
            inbound=True,
            contact_number=None,
            organization=SimpleNamespace(id="org-1"),
            workspace=None,
        ),
    )
    monkeypatch.setattr(activities, "token_usage_properties", lambda usage: {})
    monkeypatch.setattr(
        activities,
        "propose_use_cases_covering_workflows",
        lambda **kwargs: [{"use_case_id": 0, "user_intent": "Check delivery"}],
        raising=False,
    )
    monkeypatch.setattr(
        ScenarioGraph.objects, "get", lambda **kwargs: scenario_rows.row
    )
    monkeypatch.setattr(Scenarios.objects, "get", lambda **kwargs: scenario_rows.row)
    yield events
    cache.clear()


@pytest.fixture
def dataset_world(db, organization, workspace, user):
    """What the dataset reader reads for real: a source dataset with a row, an
    agent, and the scenario that points at them."""
    dataset = Dataset.no_workspace_objects.create(
        name="Source Dataset",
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
    Cell.objects.create(dataset=dataset, column=column, row=row, value="Input 0")
    agent = AgentDefinition.objects.create(
        agent_name="Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Test agent for simulation",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name="Scenario",
        source="src",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        source_type="agent_definition",
        organization=organization,
        workspace=workspace,
        simulator_agent=SimulatorAgent.objects.create(
            name="sa", prompt="p", organization=organization, workspace=workspace
        ),
        agent_definition=agent,
        status="Processing",
    )
    return SimpleNamespace(dataset=dataset, scenario=scenario, user=user)


def _run_extract_intents(request):
    result = asyncio.run(
        ActivityEnvironment().run(
            activities.extract_intents_activity,
            ExtractIntentsInput(
                scenario_id="scenario-1", graph_id="graph-1", agent_definition_data={}
            ),
        )
    )
    assert result.status == "COMPLETED", result.error


def _run_generate_column_data(request):
    result = asyncio.run(
        ActivityEnvironment().run(
            activities.generate_column_data_activity,
            GenerateColumnDataInput(
                organization_id="org-1", generation_payload={"columns": []}
            ),
        )
    )
    assert result.status == "COMPLETED", result.error


def _run_generate_synthetic_data(request):
    result = asyncio.run(
        ActivityEnvironment().run(
            activities.generate_synthetic_data_activity,
            GenerateSyntheticDataInput(
                organization_id="org-1", generation_payload={}, branch_metadata=[]
            ),
        )
    )
    assert result.status == "COMPLETED", result.error


def _run_process_branches(request):
    result = activities._process_branches_sync(
        "graph-1", {}, None, 1, "voice", usage_scope=None
    )
    assert result["status"] == "COMPLETED", result


def _run_generate_cases_for_intent(request):
    result = activities._generate_cases_for_intent_sync(
        "intent-1",
        "Check delivery",
        [],
        {"organization_id": "org-1"},
        1,
        None,
        None,
        "voice",
        "graph-1",
    )
    assert result["status"] == "COMPLETED", result


def _run_process_single_branch(request):
    result = activities._process_single_branch_sync(
        {"id": 1}, "graph-1", {"organization_id": "org-1"}, "voice"
    )
    assert result["status"] == "COMPLETED", result


def _run_create_dataset_scenario(request):
    world = request.getfixturevalue("dataset_world")
    request.getfixturevalue("scenario_rows").row = world.scenario
    # The cell writes of a generation run happen on another thread, which cannot
    # see this test's transaction; what they write is not what is checked.
    request.getfixturevalue("monkeypatch").setattr(
        Cell.objects, "bulk_update", lambda *args, **kwargs: None
    )
    result = activities._create_dataset_scenario_sync(
        str(world.user.id),
        str(world.scenario.id),
        {"dataset_id": str(world.dataset.id), "source_type": "agent_definition"},
    )
    assert result["status"] == "COMPLETED", result


def _run_create_script_scenario(request):
    result = activities._create_script_scenario_sync(
        "scenario-1",
        {
            "agent_definition_id": "agent-1",
            "script_url": "https://example.com/script.txt",
            "no_of_rows": 1,
        },
    )
    assert result["status"] == "COMPLETED", result


def _run_create_graph_scenario(request):
    result = activities._create_graph_scenario_sync(
        "scenario-1",
        {"agent_definition_id": "agent-1", "generate_graph": True, "no_of_rows": 1},
    )
    assert result["status"] == "COMPLETED", result


def _run_setup_graph_scenario(request):
    result = activities._setup_graph_scenario_sync(
        "scenario-1",
        {"agent_definition_id": "agent-1", "generate_graph": True, "no_of_rows": 1},
    )
    assert result["status"] == "COMPLETED", result


def _run_branch_analysis(request):
    analyzer = BranchDeviationAnalyzer(org_id="org-1")
    analyzer._sda = SimpleNamespace(
        llm=SimpleNamespace(cost=request.getfixturevalue("llm_cost").value)
    )
    analyzer._record_ai_credit_usage(
        "org-1", SimpleNamespace(id="call-1"), 0.0, input_fingerprint="fp-1"
    )


# Every function that sends a usage event, and the runner that makes it send
# one. A new sender with no runner fails the last test of this file.
RUNNERS = {
    "generate_synthetic_data_activity": _run_generate_synthetic_data,
    "generate_column_data_activity": _run_generate_column_data,
    "_create_dataset_scenario_sync": _run_create_dataset_scenario,
    "_create_script_scenario_sync": _run_create_script_scenario,
    "_create_graph_scenario_sync": _run_create_graph_scenario,
    "_setup_graph_scenario_sync": _run_setup_graph_scenario,
    "_extract_intents_sync": _run_extract_intents,
    "_process_branches_sync": _run_process_branches,
    "_generate_cases_for_intent_sync": _run_generate_cases_for_intent,
    "_process_single_branch_sync": _run_process_single_branch,
}
READERS = pytest.mark.parametrize(
    "run",
    [pytest.param(runner, id=name) for name, runner in RUNNERS.items()]
    + [pytest.param(_run_branch_analysis, id="BranchDeviationAnalyzer")],
)


@pytest.mark.integration
@READERS
def test_an_unknown_price_is_flagged_on_the_usage_event(
    run, request, usage_events, llm_cost
):
    llm_cost.value = dict(UNKNOWN)
    run(request)
    (event,) = usage_events
    assert event["amount"] == 0
    assert float(event["properties"]["raw_cost_usd"]) == 0
    assert event["properties"]["pricing_source"] == "unknown"


@pytest.mark.integration
@READERS
def test_the_amount_comes_from_the_billing_helper_so_its_log_line_is_written(
    run, request, usage_events, llm_cost
):
    llm_cost.value = dict(UNKNOWN)
    with patch.object(token_count_helper, "logger") as logger:
        run(request)
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[0] == "eval_cost_unknown"
    assert logger.warning.call_args.kwargs["pricing_source"] == "unknown"
    assert logger.warning.call_args.kwargs["source"].startswith("simulate_")


@pytest.mark.integration
@READERS
def test_a_known_price_is_billed_and_not_flagged(run, request, usage_events, llm_cost):
    run(request)
    (event,) = usage_events
    # Scenario creation bills several model objects, each at the stubbed cost:
    # the graph, the rows and the categories, or the graph and the cases.
    objects = {_run_create_dataset_scenario: 3, _run_create_script_scenario: 2}
    billed = objects.get(run, 1)
    assert event["amount"] == pytest.approx(1.0 * billed)
    assert float(event["properties"]["raw_cost_usd"]) == pytest.approx(0.01 * billed)
    assert "pricing_source" not in event["properties"]


@pytest.mark.integration
@READERS
def test_a_run_with_no_cost_at_all_is_not_flagged(run, request, usage_events, llm_cost):
    llm_cost.value = {}
    run(request)
    if run is _run_process_single_branch:
        # The branch description's cost is {} when its call failed: no event.
        assert usage_events == []
        return
    (event,) = usage_events
    assert event["amount"] == 0
    assert "pricing_source" not in event["properties"]


@pytest.mark.integration
def test_the_predicate_is_true_only_for_no_total_and_an_unknown_source():
    assert cost_is_unknown(dict(UNKNOWN))
    assert cost_is_unknown({"total_cost": None, "pricing_source": "unknown"})
    assert not cost_is_unknown(dict(PRICED))
    assert not cost_is_unknown({"total_cost": 0.0, "pricing_source": "unknown"})
    assert not cost_is_unknown({"total_cost": None})
    assert not cost_is_unknown({})
    assert not cost_is_unknown(None)


@pytest.mark.integration
def test_the_helper_flags_only_a_cost_that_is_unknown():
    assert activities._usage_cost(dict(UNKNOWN)) == (0, {"pricing_source": "unknown"})
    assert activities._usage_cost(dict(PRICED)) == (0.01, {})
    assert activities._usage_cost({}) == (0, {})
    assert activities._usage_cost(None) == (0, {})
    # A total of None with no source is a missing price, not a flagged one.
    assert activities._usage_cost({"total_cost": None}) == (0, {})


SYNTHETIC_AGENT_MODULE = "ee.agenthub.synthetic_data_agent.synthetic_data_agent"


def _create_dataset_scenario(world):
    return activities._create_dataset_scenario_sync(
        str(world.user.id),
        str(world.scenario.id),
        {"dataset_id": str(world.dataset.id), "source_type": "agent_definition"},
    )


@pytest.mark.integration
def test_a_failed_dataset_scenario_leaves_nothing_loading(
    usage_events, dataset_world, scenario_rows, monkeypatch
):
    scenario_rows.row = dataset_world.scenario

    def no_provider(*args, **kwargs):
        raise RuntimeError("The api_key client option must be set")

    monkeypatch.setattr(
        sys.modules[SYNTHETIC_AGENT_MODULE], "SyntheticDataAgent", no_provider
    )

    result = _create_dataset_scenario(dataset_world)

    assert result["status"] == "FAILED"
    copy = dataset_world.scenario.dataset
    assert copy.id != dataset_world.dataset.id
    statuses = dict(Column.objects.filter(dataset=copy).values_list("name", "status"))
    assert statuses.pop("input") == StatusType.COMPLETED.value
    assert statuses == dict.fromkeys(
        ("persona", "situation", "outcome", "conversation_branch", "branch_category"),
        StatusType.FAILED.value,
    )
    cells = Cell.objects.filter(dataset=copy)
    assert not cells.filter(status=CellStatus.RUNNING.value).exists()
    assert cells.get(column__name="input").status == CellStatus.PASS.value


@pytest.mark.integration
def test_a_branch_that_failed_leaves_nothing_loading_in_a_finished_scenario(
    usage_events, dataset_world, scenario_rows, monkeypatch
):
    scenario_rows.row = dataset_world.scenario

    async def refused(self, payload, **kwargs):
        raise RuntimeError("The model refused")

    monkeypatch.setattr(
        sys.modules[SYNTHETIC_AGENT_MODULE].SyntheticDataAgent,
        "generate_column_data",
        refused,
    )

    result = _create_dataset_scenario(dataset_world)

    assert result["status"] == "COMPLETED", result
    cells = Cell.objects.filter(dataset=dataset_world.scenario.dataset)
    assert not cells.filter(status=CellStatus.RUNNING.value).exists()
    assert cells.get(column__name="persona").status == CellStatus.ERROR.value


def _usage_event_senders():
    """The functions of the activities file that build a ``UsageEvent``."""
    tree = ast.parse(Path(activities.__file__).read_text(encoding="utf-8"))
    return {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(c, ast.Call)
            and isinstance(c.func, ast.Name)
            and c.func.id == "UsageEvent"
            for c in ast.walk(fn)
        )
    }


@pytest.mark.integration
def test_no_reader_reads_the_total_by_itself():
    source = Path(activities.__file__).read_text(encoding="utf-8")
    assert '"total_cost") or 0' not in source
    assert '"pricing_source") == "unknown"' not in source


@pytest.mark.integration
def test_every_function_that_sends_a_usage_event_is_run_above():
    """A new sender with no runner would send its cost unchecked."""
    assert _usage_event_senders() == set(RUNNERS)

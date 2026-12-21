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
from simulate.models import Scenarios
from simulate.models.scenario_graph import ScenarioGraph
from tfc.temporal.simulate import activities
from tfc.temporal.simulate.types import (
    ExtractIntentsInput,
    GenerateColumnDataInput,
    GenerateSyntheticDataInput,
)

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
def usage_events(monkeypatch, settings, llm_cost):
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

    def llm():
        return SimpleNamespace(cost=llm_cost.value, token_usage={})

    class FakeSyntheticDataAgent:
        def __init__(self, *args, **kwargs):
            self.llm = llm()

        async def generate_column_data(self, payload):
            return pd.DataFrame({"a": ["x"]}, index=["row-1"])

        def generate_and_validate(self, payload, **kwargs):
            return pd.DataFrame({"a": ["x"]})

    class FakeScenariosAgent:
        def __init__(self):
            self.llm = llm()

        @classmethod
        def from_serialized_agent_definition(cls, *args, **kwargs):
            return cls()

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
    stub_module(
        "ee.agenthub.scenario_graph.graph_generator",
        ConversationGraphGenerator=lambda **kwargs: SimpleNamespace(
            get_branches=lambda **kwargs: [{"start_node": "s", "end_node": "e"}],
            get_branch_with_messages_and_prompts=lambda branch, graph_id: branch,
        ),
    )
    stub_module(
        "ee.agenthub.scenario_graph.services.branch_metadata",
        create_branch_metadata_dict=lambda branch: ({}, dict(llm_cost.value)),
    )
    stub_module("ee.agenthub.scenario_graph.prompt", USER_INTENT_PROMPT="{transcript}")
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
    monkeypatch.setattr(activities, "token_usage_properties", lambda usage: {})
    monkeypatch.setattr(
        activities,
        "propose_use_cases_covering_workflows",
        lambda **kwargs: [{"use_case_id": 0, "user_intent": "Check delivery"}],
        raising=False,
    )
    row = SimpleNamespace(organization=SimpleNamespace(id="org-1"))
    monkeypatch.setattr(ScenarioGraph.objects, "get", lambda **kwargs: row)
    monkeypatch.setattr(Scenarios.objects, "get", lambda **kwargs: row)
    yield events
    cache.clear()


def _run_extract_intents():
    result = asyncio.run(
        ActivityEnvironment().run(
            activities.extract_intents_activity,
            ExtractIntentsInput(
                scenario_id="scenario-1", graph_id="graph-1", agent_definition_data={}
            ),
        )
    )
    assert result.status == "COMPLETED", result.error


def _run_generate_column_data():
    result = asyncio.run(
        ActivityEnvironment().run(
            activities.generate_column_data_activity,
            GenerateColumnDataInput(
                organization_id="org-1", generation_payload={"columns": []}
            ),
        )
    )
    assert result.status == "COMPLETED", result.error


def _run_generate_synthetic_data():
    result = asyncio.run(
        ActivityEnvironment().run(
            activities.generate_synthetic_data_activity,
            GenerateSyntheticDataInput(
                organization_id="org-1", generation_payload={}, branch_metadata=[]
            ),
        )
    )
    assert result.status == "COMPLETED", result.error


def _run_process_branches():
    result = activities._process_branches_sync(
        "graph-1", {}, None, 1, "voice", usage_scope=None
    )
    assert result["status"] == "COMPLETED", result


def _run_generate_cases_for_intent():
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


def _run_process_single_branch():
    result = activities._process_single_branch_sync(
        {"id": 1}, "graph-1", {"organization_id": "org-1"}, "voice"
    )
    assert result["status"] == "COMPLETED", result


RUNNERS = [
    _run_generate_synthetic_data,
    _run_generate_column_data,
    _run_extract_intents,
    _run_process_branches,
    _run_generate_cases_for_intent,
    _run_process_single_branch,
]
READERS = pytest.mark.parametrize("run", RUNNERS, ids=lambda f: f.__name__[5:])


@pytest.mark.unit
@READERS
def test_an_unknown_price_is_flagged_on_the_usage_event(run, usage_events, llm_cost):
    llm_cost.value = dict(UNKNOWN)
    run()
    (event,) = usage_events
    assert event["amount"] == 0
    assert event["properties"]["raw_cost_usd"] == "0"
    assert event["properties"]["pricing_source"] == "unknown"


@pytest.mark.unit
@READERS
def test_the_amount_comes_from_the_billing_helper_so_its_log_line_is_written(
    run, usage_events, llm_cost
):
    llm_cost.value = dict(UNKNOWN)
    with patch.object(token_count_helper, "logger") as logger:
        run()
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[0] == "eval_cost_unknown"
    assert logger.warning.call_args.kwargs["pricing_source"] == "unknown"
    assert logger.warning.call_args.kwargs["source"].startswith("simulate_")


@pytest.mark.unit
@READERS
def test_a_known_price_is_billed_and_not_flagged(run, usage_events, llm_cost):
    run()
    (event,) = usage_events
    assert event["amount"] == pytest.approx(1.0)
    assert event["properties"]["raw_cost_usd"] == "0.01"
    assert "pricing_source" not in event["properties"]


@pytest.mark.unit
@READERS
def test_a_run_with_no_cost_at_all_is_not_flagged(run, usage_events, llm_cost):
    # The branch description's cost is {} when it fails: a cost of 0, not an
    # unknown one.
    llm_cost.value = {}
    run()
    (event,) = usage_events
    assert event["amount"] == 0
    assert "pricing_source" not in event["properties"]


@pytest.mark.unit
def test_the_predicate_is_true_only_for_no_total_and_an_unknown_source():
    assert cost_is_unknown(dict(UNKNOWN))
    assert cost_is_unknown({"total_cost": None, "pricing_source": "unknown"})
    assert not cost_is_unknown(dict(PRICED))
    assert not cost_is_unknown({"total_cost": 0.0, "pricing_source": "unknown"})
    assert not cost_is_unknown({"total_cost": None})
    assert not cost_is_unknown({})
    assert not cost_is_unknown(None)


@pytest.mark.unit
def test_the_helper_flags_only_a_cost_that_is_unknown():
    assert activities._usage_cost(dict(UNKNOWN)) == (0, {"pricing_source": "unknown"})
    assert activities._usage_cost(dict(PRICED)) == (0.01, {})
    assert activities._usage_cost({}) == (0, {})
    assert activities._usage_cost(None) == (0, {})
    # A total of None with no source is a missing price, not a flagged one.
    assert activities._usage_cost({"total_cost": None}) == (0, {})


def _usage_event_senders():
    """Each function of the activities file that builds a ``UsageEvent``, with
    whether it takes its amount and flag from the billing helper."""
    tree = ast.parse(Path(activities.__file__).read_text(encoding="utf-8"))
    senders = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        names = {
            c.func.id
            for c in ast.walk(fn)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
        }
        spreads_flag = any(
            isinstance(n, ast.Name)
            and isinstance(n.ctx, ast.Load)
            and n.id.endswith("cost_flag")
            for n in ast.walk(fn)
        )
        if "UsageEvent" in names:
            senders[fn.name] = "_usage_cost" in names and spreads_flag
    return senders


@pytest.mark.unit
def test_the_file_has_ten_functions_that_send_a_usage_event():
    assert len(_usage_event_senders()) == 10


@pytest.mark.unit
@pytest.mark.parametrize("name", sorted(_usage_event_senders()))
def test_each_function_that_sends_a_usage_event_flags_through_the_helper(name):
    """A reader may not read its cost as ``total_cost or 0`` or leave the flag
    off its event. This covers the four readers that need a database and a
    graph to run; the other six run end to end above."""
    assert _usage_event_senders()[name], name


@pytest.mark.unit
def test_no_reader_reads_the_total_by_itself():
    source = Path(activities.__file__).read_text(encoding="utf-8")
    assert '"total_cost") or 0' not in source
    assert '"pricing_source") == "unknown"' not in source

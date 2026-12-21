"""A generation job on a model with no known price is flagged, not silently free.

A model with no price reports ``total_cost: None`` and ``pricing_source:
"unknown"``. Every simulate generation reader used to read that as 0 and send
a usage event with nothing to show the price was a guess. Like the eval
readers, each must still bill 0 for it, keep the amount in ``raw_cost_usd``
and add ``pricing_source: "unknown"`` to the event.
"""

import ast
import asyncio
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pandas as pd
import pytest
from django.core.cache import cache
from temporalio.testing import ActivityEnvironment

from simulate.models import Scenarios
from simulate.models.scenario_graph import ScenarioGraph
from tfc.temporal.simulate import activities
from tfc.temporal.simulate.types import (
    ExtractIntentsInput,
    GenerateColumnDataInput,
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

    class FakeAgent:
        def __init__(self, *args, **kwargs):
            self.llm = SimpleNamespace(cost=llm_cost.value, token_usage={})

        async def generate_column_data(self, payload):
            return pd.DataFrame({"a": ["x"]}, index=["row-1"])

    stub_module(
        "ee.agenthub.synthetic_data_agent.synthetic_data_agent",
        SyntheticDataAgent=FakeAgent,
    )
    stub_module(
        "ee.agenthub.scenario_graph.graph_generator",
        ConversationGraphGenerator=lambda **kwargs: SimpleNamespace(
            get_branches=lambda **kwargs: [{"start_node": "s", "end_node": "e"}]
        ),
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
    monkeypatch.setattr(
        "agentic_eval.core.llm.llm.LLM",
        lambda **kwargs: SimpleNamespace(cost=llm_cost.value, token_usage={}),
    )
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


READERS = pytest.mark.parametrize(
    "run", [_run_extract_intents, _run_generate_column_data], ids=lambda f: f.__name__
)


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
def test_a_known_price_is_billed_and_not_flagged(run, usage_events, llm_cost):
    run()
    (event,) = usage_events
    assert event["amount"] == pytest.approx(1.0)
    assert event["properties"]["raw_cost_usd"] == "0.01"
    assert "pricing_source" not in event["properties"]


@pytest.mark.unit
@READERS
def test_a_run_with_no_cost_at_all_is_not_flagged(run, usage_events, llm_cost):
    llm_cost.value = {}
    run()
    (event,) = usage_events
    assert event["amount"] == 0
    assert "pricing_source" not in event["properties"]


@pytest.mark.unit
def test_the_helper_flags_only_a_cost_that_is_unknown():
    assert activities._usage_cost(dict(UNKNOWN)) == (0, {"pricing_source": "unknown"})
    assert activities._usage_cost(dict(PRICED)) == (0.01, {})
    assert activities._usage_cost({}) == (0, {})
    assert activities._usage_cost(None) == (0, {})
    # A total of None with no source is a missing price, not a flagged one.
    assert activities._usage_cost({"total_cost": None}) == (0, {})


@pytest.mark.unit
def test_every_function_that_sends_a_generation_usage_event_flags_through_the_helper():
    """No reader may read a cost as ``total_cost or 0`` or leave the flag off its
    event."""
    source = Path(activities.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    senders = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        names = {c.func.id for c in calls if isinstance(c.func, ast.Name)}
        spreads_flag = any(
            isinstance(n, ast.Name)
            and isinstance(n.ctx, ast.Load)
            and n.id.endswith("cost_flag")
            for n in ast.walk(fn)
        )
        if "UsageEvent" in names:
            senders.append((fn.name, "_usage_cost" in names and spreads_flag))
    assert len(senders) >= 10, senders
    assert [name for name, uses in senders if not uses] == []
    assert '"total_cost") or 0' not in source

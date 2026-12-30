"""The trace error analysis event says its model cost was not collected.

The analysis makes real model calls, but nothing reads their cost: the agent
has no cost of its own and is built with no LLM, so the usage event bills a
model cost of 0 on every run. That 0 is a cost nobody collected, not an unknown
price, so the event carries its own ``pricing_source`` value for it and keeps
its amount. Reading the real cost is a separate decision.
"""

import sys
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core_evals.fi_utils import token_count_helper
from evaluations.tests.activity_usage_support import ids_by_run
from tracer.tasks import error_analysis


@pytest.fixture
def events(monkeypatch):
    """The usage events the analysis emits; the agent and the services are stubs."""

    class Events(list):
        cost = None

    seen = Events()
    state = seen

    def stub_module(name, **attrs):
        module = ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)

    class FakeAgent:
        def __init__(self, **kwargs):
            self.llm = None
            if state.cost is not None:
                self.cost = state.cost

        def summarize(self):
            return {"errors": []}

    stub_module(
        "ee.agenthub.traceerroragent.traceerror", TraceErrorAnalysisAgent=FakeAgent
    )
    stub_module(
        "ee.usage.utils.usage_entries",
        log_and_deduct_cost_for_api_request=lambda **kwargs: MagicMock(),
        refund_cost_for_api_call=lambda *args, **kwargs: None,
    )
    stub_module(
        "ee.usage.schemas.event_types",
        BillingEventType=SimpleNamespace(TRACE_ERROR_ANALYSIS="trace_error_analysis"),
    )
    stub_module("ee.usage.schemas.events", UsageEvent=dict)
    stub_module("ee.usage.services.emitter", emit=seen.append)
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

    project = SimpleNamespace(id="project-1", organization=SimpleNamespace(id="org-1"))
    from tracer.models.project import Project
    from tracer.models.trace_error_analysis import TraceErrorAnalysis
    from tracer.queries import deep_analysis_state

    monkeypatch.setattr(
        Project.objects,
        "select_related",
        lambda *args: SimpleNamespace(
            filter=lambda **kwargs: SimpleNamespace(first=lambda: project)
        ),
    )
    monkeypatch.setattr(
        TraceErrorAnalysis.objects,
        "filter",
        lambda **kwargs: SimpleNamespace(first=lambda: None),
    )
    monkeypatch.setattr(
        deep_analysis_state, "set_failed", lambda trace_id, *, project_id: None
    )
    monkeypatch.setattr(
        deep_analysis_state, "clear", lambda trace_id, *, project_id: None
    )

    @contextmanager
    def reader():
        yield SimpleNamespace(root_ids_by_trace_ids=lambda *a, **k: {"trace-1": "root"})

    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", reader)
    monkeypatch.setattr(
        "tracer.queries.helpers.get_default_workspace_for_project",
        lambda project: SimpleNamespace(id="workspace-1"),
    )
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr(error_analysis, "close_old_connections", lambda: None)
    return seen


def _run():
    result = error_analysis.analyze_single_trace(
        "trace-1", "task-1", ingest_embeddings=False, project_id="project-1"
    )
    assert result["success"] is True, result


def test_the_event_says_its_cost_was_not_collected(events):
    _run()
    (event,) = events
    assert event["properties"]["pricing_source"] == "not_collected"


def test_the_event_is_not_marked_as_an_unknown_price(events):
    _run()
    (event,) = events
    assert event["properties"]["pricing_source"] != "unknown"


def test_the_amount_and_the_raw_cost_stay_what_they_were(events):
    _run()
    (event,) = events
    assert event["amount"] == 0
    assert event["properties"]["raw_cost_usd"] == "0"


def test_a_cost_the_agent_does_report_is_still_billed_and_marked(events):
    events.cost = {"total_cost": 0.02}
    _run()
    (event,) = events
    assert event["amount"] == pytest.approx(2.0)
    assert event["properties"]["raw_cost_usd"] == "0.02"
    assert event["properties"]["pricing_source"] == "not_collected"


def test_no_unknown_price_warning_is_logged_for_a_cost_nobody_collected(events):
    """The event is marked directly, not through the helper that logs an
    unknown price, so a run of this task writes no ``eval_cost_unknown`` line."""
    with patch.object(token_count_helper, "logger") as logger:
        _run()
    logger.warning.assert_not_called()


@pytest.fixture
def event_id_of_a_step():
    """Read before ``events`` puts its stubs in place."""
    from ee.usage.schemas.events import stable_evaluation_event_id

    return stable_evaluation_event_id


@pytest.mark.requires_ee
def test_the_event_keeps_its_id_when_the_task_runs_again(event_id_of_a_step, events):
    stub = sys.modules["ee.usage.schemas.events"]
    stub.stable_evaluation_event_id = event_id_of_a_step
    ids = ids_by_run(_run, events)
    assert ids.first_try == ids.second_try
    every = ids.first_try | ids.scheduled_once_more | ids.new_run
    assert None not in every and len(every) == 3
    assert ids.outside == {None}

"""Eval-task Data Injection contexts: switch, run-scoped cache and read cap.

* ``AGENT_EVAL_CONTEXT_DIGEST_TASKS`` off (the default): eval tasks build
  exactly the contexts, with exactly the reads, they built before the span
  input/output digest existed.
* On: each trace / session context is built once per eval run, however many
  spans of it the run evaluates, and the session read is capped.

Synthetic ids only; an autospec reader stands in for ClickHouse.
"""

import inspect
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from tracer.services.trajectdb.span_reader import (
    BoundedSpanList,
)
from tracer.tests.test_eval_native_cost_coverage import START
from tracer.utils import eval as eval_module

pytestmark = pytest.mark.unit

PROJECT = str(uuid4())
ORG = str(uuid4())
SESSION = str(uuid4())
TRACES = ("trace-a", "trace-b")
AGENT = {"eval_type_id": "AgentEvaluator"}
ALL_FLAGS = {
    "run_config": {
        "data_injection": {
            "span_context": True,
            "trace_context": True,
            "session_context": True,
        }
    }
}


class _NoPgTraces:
    """Collector-ingested traces: no Postgres ``Trace`` rows at all."""

    def order_by(self, *_args):
        return self

    def __getitem__(self, _key):
        return []

    def count(self):
        return 0

    def values_list(self, *_args, **_kwargs):
        return []


def _bounded(rows):
    """A capped read that returned every row (the cap was not reached)."""
    rows = list(rows)
    return BoundedSpanList(spans=rows, total=len(rows))


def _project():
    return SimpleNamespace(organization_id=ORG)


def _eval_span(n, *, fk_session=None):
    """A span under evaluation, as the eval loader hands it over."""
    return SimpleNamespace(
        id=f"reply-{n % 2}-{n}",
        trace_id=TRACES[n % 2],
        project_id=PROJECT,
        project=_project(),
        trace=SimpleNamespace(session=fk_session),
        name="compose_reply",
        observation_type="llm",
        status="OK",
        status_message=None,
        model="m",
        latency_ms=10,
        total_tokens=5,
        cost=None,
        input="question",
        output="It is complete.",
    )


def _template(**config):
    return SimpleNamespace(config={**AGENT, **config}, criteria=None)


@pytest.fixture
def digest_on(settings):
    settings.AGENT_EVAL_CONTEXT_DIGEST_TASKS = True


@pytest.fixture
def digest_off(settings):
    settings.AGENT_EVAL_CONTEXT_DIGEST_TASKS = False


def test_task_flag_defaults_off_and_playground_flag_on():
    from django.conf import settings as django_settings

    assert django_settings.AGENT_EVAL_CONTEXT_DIGEST_TASKS is False
    assert django_settings.AGENT_EVAL_CONTEXT_DIGEST_PLAYGROUND is True


# ── (i) one read per context per run ─────────────────────────────────────────


TRACE_ONLY = {"run_config": {"data_injection": {"trace_context": True}}}


def _unscoped_session(**overrides):
    fields = {
        "id": SESSION,
        "project_id": None,
        "name": "synthetic",
        "bookmarked": False,
        "created_at": START,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _scope_wrapper_layers(func):
    """The layers of ``func``'s decorator chain that are the
    ``_with_eval_context_cache`` wrapper (same code object), outermost first."""
    scope_code = eval_module._with_eval_context_cache(lambda: None).__code__
    layers = []
    while func is not None:
        if getattr(func, "__code__", None) is scope_code:
            layers.append(func)
        func = getattr(func, "__wrapped__", None)
    return layers


@pytest.mark.parametrize(
    "name",
    [
        "_execute_evaluation",
        "_execute_evaluation_for_trace",
        "_execute_evaluation_for_session",
        "eval_observation_span_runner",
    ],
)
def test_run_entry_points_open_a_scope(name):
    # Each run entry point carries the scope wrapper itself (not merely some
    # functools.wraps decorator) directly around its own body; what that
    # wrapper does is pinned by test_scope_wrapper_opens_and_drops_the_cache.
    func = getattr(eval_module, name)
    layers = _scope_wrapper_layers(func)
    assert len(layers) == 1, name
    inner = layers[0].__wrapped__
    assert inner.__name__ == name
    assert getattr(inner, "__wrapped__", None) is None


def test_scope_wrapper_opens_and_drops_the_cache():
    seen = []

    @eval_module._with_eval_context_cache
    def run():
        seen.append(eval_module._eval_context_cache.get())

    run()
    assert seen == [{}]
    assert eval_module._eval_context_cache.get() is None


# ── (ii) the cap ────────────────────────────────────────────────────────────


class _RecordingClient:
    """Records each statement; the main read returns ``rows``, a count
    statement returns ``count``."""

    def __init__(self, rows, count):
        self.calls = []
        self._rows = rows
        self._count = count

    def query(self, sql, parameters=None, settings=None):
        self.calls.append((sql, dict(parameters or {})))
        if sql.startswith("SELECT count()"):
            return SimpleNamespace(result_rows=[(self._count,)])
        return SimpleNamespace(result_rows=list(self._rows))


def _session_vehicle():
    return SimpleNamespace(
        id=SESSION,
        project_id=PROJECT,
        name="synthetic",
        bookmarked=False,
        created_at=START,
    )


# ── (iii) task flag off: no extra reads, original contexts ──────────────────


# The payload keys eval tasks sent before the digest existed.
ORIGINAL_SPAN_CONTEXT_KEYS = {
    "id",
    "name",
    "observation_type",
    "status",
    "status_message",
    "model",
    "latency_ms",
    "total_tokens",
    "cost",
}
ORIGINAL_TRACE_CONTEXT_KEYS = {
    "id",
    "name",
    "created_at",
    "span_count",
    "error_count",
    "total_tokens",
    "total_latency_ms",
    "total_cost",
    "cost_coverage",
    "cost_note",
    "has_error",
    "spans",
}
# Tool-call retry evidence is part of every trace_context, flag on or off:
# the deterministic tool-call recovery evaluator reads it.
TRACE_TOOL_EVIDENCE_KEYS = {"span_evidence_available", "spans_truncated"}
ORIGINAL_SESSION_CONTEXT_KEYS = {
    "id",
    "name",
    "project_id",
    "bookmarked",
    "created_at",
    "trace_count",
    "total_spans",
    "error_count",
    "total_tokens",
    "total_cost",
    "cost_coverage",
    "cost_note",
    "start_time",
    "end_time",
    "duration_seconds",
    "traces",
}


def _listed_spans(n):
    """The span listing the original builders emit for ``TRACES[n]``."""
    return [
        {
            "id": f"tool-{n}",
            "name": "lookup",
            "observation_type": "tool",
            "status": "",
            "parent_span_id": None,
        },
        {
            "id": f"reply-{n}",
            "name": "chat",
            "observation_type": "llm",
            "status": "",
            "parent_span_id": f"tool-{n}",
        },
    ]


def _assert_original_session_values(session, name):
    """Values, not only keys, of the original session payload built from
    ``_session_rows`` (collector traces, no Postgres rows)."""
    assert set(session) == ORIGINAL_SESSION_CONTEXT_KEYS
    assert session["id"] == SESSION
    assert session["name"] == name
    assert session["project_id"] == PROJECT
    assert session["bookmarked"] is False
    assert session["created_at"] == START.isoformat()
    assert session["trace_count"] == len(TRACES)
    assert session["total_spans"] == 4
    assert session["error_count"] == 0
    assert session["total_cost"] == 0
    assert session["cost_note"].startswith("Costs describe observed additive usage")
    assert session["start_time"] == str(START)
    assert session["end_time"] == str(START + timedelta(seconds=1))
    assert session["duration_seconds"] == 1.0
    assert [t["id"] for t in session["traces"]] == list(TRACES)
    for n, summary in enumerate(session["traces"]):
        assert summary["name"] == "lookup"
        assert summary["created_at"] == (START + timedelta(hours=n)).isoformat()
        assert summary["span_count"] == 2
        assert summary["error_count"] == 0
        assert summary["has_error"] is False
        assert summary["spans"] == _listed_spans(n)


# ── the task setting reaches the evaluator ──────────────────────────────────


@pytest.mark.parametrize(
    "name",
    [
        "_execute_evaluation",
        "_execute_evaluation_for_trace",
        "_execute_evaluation_for_session",
        "_execute_composite_on_span",
        "_execute_composite_on_trace",
        "_execute_composite_on_session",
    ],
)
def test_task_eval_requests_carry_the_task_setting(name):
    # Each eval-task EvalRequest (and each composite task's children) passes
    # the task setting to the evaluator, so with it off the evaluator keeps
    # its earlier Data Injection handling.
    source = inspect.getsource(getattr(eval_module, name))
    assert "agent_context_evidence=task_context_digest_enabled()" in source


class _Evaluator:
    context_evidence = True

    def __init__(self):
        self.seen = None

    def run(self, **_kwargs):
        self.seen = self.context_evidence
        return {}


@pytest.mark.parametrize("evidence", [True, False])
def test_run_eval_hands_the_setting_to_the_evaluator(monkeypatch, evidence):
    from evaluations.engine import runner

    evaluator = _Evaluator()
    monkeypatch.setattr(runner, "get_eval_class", lambda _type_id: _Evaluator)
    monkeypatch.setattr(
        runner, "create_eval_instance", lambda **_kwargs: (evaluator, None)
    )
    monkeypatch.setattr(runner, "prepare_run_params", lambda **_kwargs: {})
    monkeypatch.setattr(
        "evaluations.engine.preprocessing.preprocess_inputs",
        lambda _name, params: params,
    )
    monkeypatch.setattr(runner, "extract_raw_result", lambda _raw, _template: {})
    seen_format_kwargs: dict = {}
    monkeypatch.setattr(
        runner,
        "format_eval_value",
        lambda _resp, _template, **kwargs: (seen_format_kwargs.update(kwargs), None)[1],
    )
    template = SimpleNamespace(name="synthetic", config=dict(AGENT))

    runner.run_eval(
        runner.EvalRequest(
            eval_template=template, inputs={}, agent_context_evidence=evidence
        )
    )

    assert evaluator.seen is evidence
    assert "multi_choice" in seen_format_kwargs
    assert seen_format_kwargs["multi_choice"] is False
    # The class default is untouched: the setting lives on this instance only.
    assert _Evaluator.context_evidence is True


@pytest.mark.parametrize("evidence", [True, False])
def test_composite_child_hands_the_setting_to_run_eval_func(monkeypatch, evidence):
    from model_hub.utils import composite_execution

    seen = {}

    def run_eval_func(*_args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop after the call")

    monkeypatch.setattr(
        composite_execution,
        "resolve_child_binding",
        lambda *_args, **_kwargs: ({}, None),
    )
    monkeypatch.setattr("model_hub.views.utils.evals.run_eval_func", run_eval_func)

    result = composite_execution._execute_child(
        child_template=SimpleNamespace(id="child", name="synthetic child"),
        link=SimpleNamespace(order=0, pinned_version=None),
        weight=1,
        mapping={},
        config={},
        model=None,
        org=None,
        workspace=None,
        input_data_types={},
        row_context=None,
        span_context=None,
        trace_context=None,
        session_context=None,
        call_context=None,
        error_localizer=False,
        source="tracer_composite",
        agent_context_evidence=evidence,
    )

    assert result.status == "failed"
    assert seen["agent_context_evidence"] is evidence

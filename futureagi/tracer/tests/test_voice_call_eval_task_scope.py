"""Tests for voice-call eval-task scope parity with list_voice_calls."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.utils import eval_tasks as eval_tasks_mod
from tracer.utils.eval_tasks import parsing_evaltask_filters, process_eval_task

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _allow_legacy_dispatcher_for_unit_scope_tests(monkeypatch):
    monkeypatch.setattr(eval_tasks_mod, "_bridge_retired_dispatcher", lambda _t: False)


def test_parsing_evaltask_filters_binds_time_field():
    window = ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]
    q_default, _ = parsing_evaltask_filters(
        {"date_range": window, "created_at": window[0]},
        row_type=RowType.SPANS,
    )
    q_voice, _ = parsing_evaltask_filters(
        {"date_range": window, "created_at": window[0]},
        row_type=RowType.VOICE_CALLS,
        time_field="start_time",
    )

    assert "created_at__range" in str(q_default)
    assert "created_at__gte" in str(q_default)
    assert "start_time__range" in str(q_voice)
    assert "start_time__gte" in str(q_voice)


def _seed_voice_graph(project):
    anchor = timezone.now().replace(microsecond=0)
    trace_a = Trace.objects.create(
        project=project,
        name="Trace A (conversation)",
        input={"prompt": "a"},
        output={"response": "a"},
        metadata={},
    )
    trace_b = Trace.objects.create(
        project=project,
        name="Trace B (llm)",
        input={"prompt": "b"},
        output={"response": "b"},
        metadata={},
    )

    def _mk(span_id, trace, parent_span_id, obs_type, start):
        return ObservationSpan.objects.create(
            id=span_id,
            project=project,
            trace=trace,
            parent_span_id=parent_span_id,
            name=f"Span {span_id}",
            observation_type=obs_type,
            start_time=start,
            end_time=start + timedelta(seconds=1),
            input={"messages": [{"role": "user", "content": span_id}]},
            output={"choices": [{"message": {"content": span_id}}]},
            span_attributes={
                "input": {"value": span_id},
                "output": {"value": span_id},
            },
            model="gpt-4",
            status="OK",
        )

    return {
        "anchor": anchor,
        "conv_root": _mk("vc_conv_root", trace_a, None, "conversation", anchor),
        "conv_child": _mk(
            "vc_conv_child", trace_a, "vc_conv_root", "conversation", anchor
        ),
        "llm_root": _mk("vc_llm_root", trace_b, None, "llm", anchor),
    }


def _make_task(project, eval_template, *, row_type, filters):
    config = CustomEvalConfig.objects.create(
        project=project,
        eval_template=eval_template,
        name="Voice Scope Parity Config",
        mapping={"input": "input.value", "output": "output.value"},
    )
    task = EvalTask.objects.create(
        project=project,
        name=f"Voice Scope Parity ({row_type})",
        filters=filters,
        sampling_rate=100.0,
        run_type=RunType.HISTORICAL,
        row_type=row_type,
        status=EvalTaskStatus.PENDING,
        spans_limit=100,
    )
    task.evals.add(config)
    return task


def test_voice_calls_dispatches_only_conversation_root_spans(
    observe_project, eval_template, monkeypatch
):
    graph = _seed_voice_graph(observe_project)
    task = _make_task(
        observe_project,
        eval_template,
        row_type=RowType.VOICE_CALLS,
        filters={"project_id": str(observe_project.id)},
    )
    dispatched: list[str] = []
    monkeypatch.setattr(
        eval_tasks_mod.evaluate_observation_span_observe,
        "delay",
        lambda span_id, *_args, **_kwargs: dispatched.append(span_id),
    )

    process_eval_task._original_func(str(task.id))

    assert dispatched == [graph["conv_root"].id]


def test_voice_calls_date_range_binds_to_start_time(
    observe_project, eval_template, monkeypatch
):
    graph = _seed_voice_graph(observe_project)
    anchor = graph["anchor"]
    past_start = anchor - timedelta(days=30)
    out_of_window = ObservationSpan.objects.create(
        id="vc_conv_root_past",
        project=observe_project,
        trace=Trace.objects.create(
            project=observe_project,
            name="Trace past",
            input={},
            output={},
            metadata={},
        ),
        parent_span_id=None,
        name="Span past conversation",
        observation_type="conversation",
        start_time=past_start,
        end_time=past_start + timedelta(seconds=1),
        input={},
        output={},
        span_attributes={"input": {"value": "past"}, "output": {"value": "past"}},
        model="gpt-4",
        status="OK",
    )
    task = _make_task(
        observe_project,
        eval_template,
        row_type=RowType.VOICE_CALLS,
        filters={
            "project_id": str(observe_project.id),
            "date_range": [
                (anchor - timedelta(hours=1)).isoformat(),
                (anchor + timedelta(hours=1)).isoformat(),
            ],
        },
    )
    dispatched: list[str] = []
    monkeypatch.setattr(
        eval_tasks_mod.evaluate_observation_span_observe,
        "delay",
        lambda span_id, *_args, **_kwargs: dispatched.append(span_id),
    )

    process_eval_task._original_func(str(task.id))

    assert dispatched == [graph["conv_root"].id]
    assert out_of_window.id not in dispatched


def test_spans_row_type_keeps_unrestricted_dispatch(
    observe_project, eval_template, monkeypatch
):
    graph = _seed_voice_graph(observe_project)
    task = _make_task(
        observe_project,
        eval_template,
        row_type=RowType.SPANS,
        filters={"project_id": str(observe_project.id)},
    )
    dispatched: list[str] = []
    monkeypatch.setattr(
        eval_tasks_mod.evaluate_observation_span_observe,
        "delay",
        lambda span_id, *_args, **_kwargs: dispatched.append(span_id),
    )

    process_eval_task._original_func(str(task.id))

    assert set(dispatched) == {
        graph["conv_root"].id,
        graph["conv_child"].id,
        graph["llm_root"].id,
    }

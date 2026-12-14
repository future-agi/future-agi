"""Voice-call eval-task scope parity tests."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from tracer.models.eval_task import EvalTask, RowType, RunType
from tracer.models.observation_span import ObservationSpan
from tracer.models.trace import Trace
from tracer.utils.eval_tasks import parsing_evaltask_filters, process_eval_task


def test_parsing_evaltask_filters_binds_time_field():
    now = timezone.now()
    later = now + timedelta(hours=1)

    q_default, _ = parsing_evaltask_filters(
        {"date_range": [now, later], "created_at": now},
        row_type=RowType.SPANS,
    )
    assert "created_at__range" in str(q_default)
    assert "created_at__gte" in str(q_default)

    q_voice, _ = parsing_evaltask_filters(
        {"date_range": [now, later], "created_at": now},
        row_type=RowType.VOICE_CALLS,
        time_field="start_time",
    )
    assert "start_time__range" in str(q_voice)
    assert "start_time__gte" in str(q_voice)
    assert "created_at__range" not in str(q_voice)
    assert "created_at__gte" not in str(q_voice)


@pytest.mark.django_db
def test_process_eval_task_voice_calls_selects_only_root_conversation_spans_in_start_time_window(
    organization, user
):
    from tracer.models.project import Project

    project = Project.objects.create(
        name="Voice Parity Project",
        organization=organization,
        created_by=user,
    )
    anchor = timezone.now().replace(microsecond=0)
    trace_a = Trace.objects.create(
        project=project,
        name="Trace A",
        input={"prompt": "a"},
        output={"response": "a"},
        metadata={},
    )
    trace_b = Trace.objects.create(
        project=project,
        name="Trace B",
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
            span_attributes={},
            model="gpt-4",
            status="OK",
        )

    conv_root_in = _mk("vc_conv_root_in", trace_a, None, "conversation", anchor)
    _mk("vc_conv_child", trace_a, "vc_conv_root_in", "conversation", anchor)
    _mk("vc_llm_root", trace_b, None, "llm", anchor)
    _mk(
        "vc_conv_root_out",
        trace_b,
        None,
        "conversation",
        anchor - timedelta(days=5),
    )

    eval_task = EvalTask.objects.create(
        name="Voice Parity Task",
        project=project,
        organization=organization,
        created_by=user,
        run_type=RunType.HISTORICAL,
        row_type=RowType.VOICE_CALLS,
        filters={
            "project_id": str(project.id),
            "date_range": [
                anchor - timedelta(hours=1),
                anchor + timedelta(hours=1),
            ],
        },
        sampling_rate=1.0,
        spans_limit=100,
    )

    dispatched: list[str] = []

    def _fake_dispatch(entity_id, *_args, **_kwargs):
        dispatched.append(str(entity_id))

    with (
        patch(
            "tracer.utils.eval_tasks.evaluate_observation_span_observe", _fake_dispatch
        ),
        patch("tracer.utils.eval_tasks.track_mixpanel_event"),
    ):
        process_eval_task(str(eval_task.id))

    assert dispatched == [str(conv_root_in.id)]

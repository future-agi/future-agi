"""Session ordering root-span lookups stay scoped to the session's project.

Verifies against real PostgreSQL ``Trace``, ``ObservationSpan``,
``CustomEvalConfig``, and ``EvalLogger`` rows that another project's root span
carrying a colliding ``trace_id`` with an earlier ``start_time`` does not alter
session trace order across ``_resolve_session_path``, ``_process_session_mapping``,
and end-to-end ``evaluate_trace_session_observe`` execution.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

# Cycle-breaker -- same rationale as ``test_session_mapping_project_scope``.
import model_hub.tasks  # noqa: F401
from accounts.models.organization import Organization
from evaluations.engine.runner import EvalResult
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.utils.eval import (
    _process_session_mapping,
    _resolve_session_path,
    evaluate_trace_session_observe,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

FIRST_MARKER = "session-turn-first-marker"
SECOND_MARKER = "session-turn-second-marker"
OTHER_MARKER = "other-project-colliding-root-marker"


class _SessionTraceReader:
    """ClickHouse reader stand-in returning a session's trace IDs."""

    def __init__(self, trace_ids):
        self.trace_ids = [str(tid) for tid in trace_ids]
        self.session_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def session_trace_ids(self, project_id, session_id):
        self.session_calls.append((project_id, session_id))
        return list(self.trace_ids)


def _create_root_span(project, trace, *, name: str, marker: str, start_time):
    return ObservationSpan.objects.create(
        id=f"span_{uuid4().hex[:16]}",
        project=project,
        trace=trace,
        parent_span_id=None,
        name=name,
        observation_type="llm",
        input={"q": marker},
        output={"a": f"reply-{marker}"},
        start_time=start_time,
        end_time=start_time + timedelta(seconds=1),
    )


def _create_child_span(project, trace, *, name: str, marker: str, start_time):
    return ObservationSpan.objects.create(
        id=f"span_{uuid4().hex[:16]}",
        project=project,
        trace=trace,
        parent_span_id=f"missing_root_{uuid4().hex[:8]}",
        name=name,
        observation_type="llm",
        input={"q": marker},
        output={"a": f"reply-{marker}"},
        start_time=start_time,
        end_time=start_time + timedelta(seconds=1),
    )


@pytest.fixture
def other_project():
    return Project.objects.create(
        name=f"other-org-project-{uuid4()}",
        organization=Organization.objects.create(
            name=f"Other ordering org {uuid4().hex[:8]}"
        ),
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def eval_template(organization):
    return EvalTemplate.no_workspace_objects.create(
        name=f"session-order-template-{uuid4().hex[:8]}",
        organization=organization,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": ["first_turn", "second_turn", "transcript"],
        },
    )


def test_other_project_earlier_root_span_does_not_reorder_session_traces(
    observe_project, other_project, eval_template, settings, monkeypatch
):
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    shared_ts = timezone.now()

    trace_first = Trace.objects.create(
        project=observe_project,
        name="first",
        input={"q": FIRST_MARKER},
        output={"a": "first-answer"},
    )
    trace_second = Trace.objects.create(
        project=observe_project,
        name="second",
        input={"q": SECOND_MARKER},
        output={"a": "second-answer"},
    )
    Trace.objects.filter(id__in=[trace_first.id, trace_second.id]).update(
        created_at=shared_ts
    )

    _create_root_span(
        observe_project,
        trace_first,
        name="own-root-first",
        marker=FIRST_MARKER,
        start_time=shared_ts + timedelta(seconds=10),
    )
    _create_root_span(
        observe_project,
        trace_second,
        name="own-root-second",
        marker=SECOND_MARKER,
        start_time=shared_ts + timedelta(seconds=20),
    )
    # Colliding trace_id in another project with an earlier root span must not
    # pull ``trace_second`` ahead of ``trace_first``.
    _create_root_span(
        other_project,
        trace_second,
        name="other-project-earlier-root",
        marker=OTHER_MARKER,
        start_time=shared_ts - timedelta(seconds=60),
    )

    reader = _SessionTraceReader([trace_second.id, trace_first.id])
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)

    session = TraceSession(
        id=uuid4(),
        project_id=observe_project.id,
        name="ordering-session",
        bookmarked=False,
    )

    traces = _resolve_session_path(session, "traces")
    assert [str(t.id) for t in traces] == [str(trace_first.id), str(trace_second.id)]
    assert _resolve_session_path(session, "traces.0.input") == {"q": FIRST_MARKER}
    assert _resolve_session_path(session, "traces.1.input") == {"q": SECOND_MARKER}

    for transcript_field in ("transcript", "transcript_full"):
        rendered = _resolve_session_path(session, transcript_field)
        assert FIRST_MARKER in rendered
        assert SECOND_MARKER in rendered
        assert OTHER_MARKER not in rendered
        assert rendered.index(FIRST_MARKER) < rendered.index(SECOND_MARKER)

    mapped = _process_session_mapping(
        {
            "first_turn": "traces.0.input",
            "second_turn": "traces.1.input",
            "transcript": "transcript",
        },
        session,
        eval_template.id,
    )
    assert FIRST_MARKER in mapped["first_turn"]
    assert SECOND_MARKER in mapped["second_turn"]
    transcript = mapped["transcript"]
    assert transcript.index(FIRST_MARKER) < transcript.index(SECOND_MARKER)


def test_other_project_earlier_root_span_does_not_override_created_at_fallback(
    observe_project, other_project, settings, monkeypatch
):
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    base_ts = timezone.now()

    trace_first = Trace.objects.create(
        project=observe_project,
        name="first-with-root",
        input={"q": FIRST_MARKER},
    )
    trace_second = Trace.objects.create(
        project=observe_project,
        name="second-no-own-root",
        input={"q": SECOND_MARKER},
    )
    Trace.objects.filter(id=trace_first.id).update(
        created_at=base_ts + timedelta(seconds=10)
    )
    Trace.objects.filter(id=trace_second.id).update(
        created_at=base_ts + timedelta(seconds=20)
    )

    _create_root_span(
        observe_project,
        trace_first,
        name="own-root-first",
        marker=FIRST_MARKER,
        start_time=base_ts + timedelta(seconds=10),
    )
    _create_child_span(
        observe_project,
        trace_second,
        name="own-non-root-second",
        marker=SECOND_MARKER,
        start_time=base_ts + timedelta(seconds=20),
    )
    # ``trace_second`` has no root span in ``observe_project``, so its ordering
    # falls back to ``created_at`` (+20s); another project's root span (-60s)
    # must not override that fallback.
    _create_root_span(
        other_project,
        trace_second,
        name="other-project-root-on-rootless-trace",
        marker=OTHER_MARKER,
        start_time=base_ts - timedelta(seconds=60),
    )

    reader = _SessionTraceReader([trace_second.id, trace_first.id])
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)

    session = TraceSession(
        id=uuid4(),
        project_id=observe_project.id,
        name="fallback-ordering-session",
        bookmarked=False,
    )

    traces = _resolve_session_path(session, "traces")
    assert [str(t.id) for t in traces] == [str(trace_first.id), str(trace_second.id)]
    assert _resolve_session_path(session, "traces.0.input") == {"q": FIRST_MARKER}
    assert _resolve_session_path(session, "traces.1.input") == {"q": SECOND_MARKER}


def test_same_project_earlier_root_span_still_controls_session_order(
    observe_project, settings, monkeypatch
):
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    shared_ts = timezone.now()

    trace_a = Trace.objects.create(
        project=observe_project, name="trace-a", input={"q": FIRST_MARKER}
    )
    trace_b = Trace.objects.create(
        project=observe_project, name="trace-b", input={"q": SECOND_MARKER}
    )
    Trace.objects.filter(id__in=[trace_a.id, trace_b.id]).update(created_at=shared_ts)

    _create_root_span(
        observe_project,
        trace_a,
        name="own-root-later",
        marker=FIRST_MARKER,
        start_time=shared_ts + timedelta(seconds=20),
    )
    _create_root_span(
        observe_project,
        trace_b,
        name="own-root-earlier",
        marker=SECOND_MARKER,
        start_time=shared_ts + timedelta(seconds=5),
    )

    reader = _SessionTraceReader([trace_a.id, trace_b.id])
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)

    session = TraceSession(
        id=uuid4(),
        project_id=observe_project.id,
        name="same-project-ordering-session",
        bookmarked=False,
    )

    traces = _resolve_session_path(session, "traces")
    assert [str(t.id) for t in traces] == [str(trace_b.id), str(trace_a.id)]
    assert _resolve_session_path(session, "traces.0.input") == {"q": SECOND_MARKER}


def test_evaluate_trace_session_observe_uses_project_scoped_order_and_persists_logger(
    observe_project, other_project, eval_template, settings, monkeypatch
):
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    shared_ts = timezone.now()
    session_id = str(uuid4())

    trace_first = Trace.objects.create(
        project=observe_project,
        name="session-first",
        input={"q": FIRST_MARKER},
        output={"a": "first-answer"},
    )
    trace_second = Trace.objects.create(
        project=observe_project,
        name="session-second",
        input={"q": SECOND_MARKER},
        output={"a": "second-answer"},
    )
    Trace.objects.filter(id__in=[trace_first.id, trace_second.id]).update(
        created_at=shared_ts
    )

    _create_root_span(
        observe_project,
        trace_first,
        name="own-root-first",
        marker=FIRST_MARKER,
        start_time=shared_ts + timedelta(seconds=10),
    )
    _create_root_span(
        observe_project,
        trace_second,
        name="own-root-second",
        marker=SECOND_MARKER,
        start_time=shared_ts + timedelta(seconds=20),
    )
    _create_root_span(
        other_project,
        trace_second,
        name="other-project-earlier-root",
        marker=OTHER_MARKER,
        start_time=shared_ts - timedelta(seconds=60),
    )

    custom_eval_config = CustomEvalConfig.objects.create(
        name=f"session-order-config-{uuid4().hex[:8]}",
        eval_template=eval_template,
        project=observe_project,
        model="gpt-4o-mini",
        mapping={
            "first_turn": "traces.0.input",
            "second_turn": "traces.1.input",
            "transcript": "transcript",
        },
        config={},
    )

    reader = _SessionTraceReader([trace_second.id, trace_first.id])
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)
    monkeypatch.setattr(
        "tracer.services.trajectdb.trace_session_dict_reader."
        "resolve_session_fields",
        lambda ids, **_kwargs: {
            session_id: {
                "display_name": "Ordered Session",
                "external_session_id": "ext-ordered-session",
                "first_seen": shared_ts,
                "bookmarked": False,
            }
        },
    )
    monkeypatch.setattr(
        "tracer.utils.eval._redirect_retired_eval_task_activity",
        lambda _eval_task_id: False,
    )
    monkeypatch.setattr("tracer.utils.eval.log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr("tracer.utils.eval._emit_eval_billing", lambda **_kwargs: None)

    captured_requests = []

    def _fake_run_eval(request):
        captured_requests.append(request)
        return EvalResult(
            value=0.9,
            data=dict(request.inputs),
            reason="Ordered session graded cleanly",
            failure=None,
            runtime=0.05,
            model_used="gpt-4o-mini",
            metrics=None,
            metadata={},
            output_type="score",
        )

    monkeypatch.setattr("evaluations.engine.run_eval", _fake_run_eval, raising=False)
    monkeypatch.setattr(
        "evaluations.engine.runner.run_eval", _fake_run_eval, raising=False
    )

    outcome = evaluate_trace_session_observe._original_func(
        session_id=session_id,
        custom_eval_config_id=str(custom_eval_config.id),
    )

    assert outcome is True
    assert len(captured_requests) == 1
    eval_inputs = captured_requests[0].inputs
    assert FIRST_MARKER in eval_inputs["first_turn"]
    assert SECOND_MARKER not in eval_inputs["first_turn"]
    assert SECOND_MARKER in eval_inputs["second_turn"]
    transcript = eval_inputs["transcript"]
    assert OTHER_MARKER not in transcript
    assert transcript.index(FIRST_MARKER) < transcript.index(SECOND_MARKER)

    logger_row = EvalLogger.objects.get(
        trace_session_id=session_id,
        custom_eval_config=custom_eval_config,
    )
    assert logger_row.error is False
    assert logger_row.output_float == 0.9
    assert FIRST_MARKER in logger_row.results_explanation["data"]["first_turn"]
    assert SECOND_MARKER in logger_row.results_explanation["data"]["second_turn"]

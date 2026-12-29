"""Session mapping reads only trace rows of the session's own project.

A session's trace ids come from its spans, and a client can stamp any trace id
on a span. These tests give a session in project A the id of a trace that only
exists in another organization's project B, and check that no read on the
mapping path returns B's trace.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

# Cycle-breaker -- same rationale as ``test_session_path_resolver``.
import model_hub.tasks  # noqa: F401, E402
from accounts.models.organization import Organization  # noqa: E402
from model_hub.models.choices import OwnerChoices  # noqa: E402
from model_hub.models.evals_metric import EvalTemplate  # noqa: E402
from tracer.models.observation_span import ObservationSpan  # noqa: E402
from tracer.models.project import Project  # noqa: E402
from tracer.models.trace import Trace  # noqa: E402
from tracer.models.trace_session import TraceSession  # noqa: E402
from tracer.services.clickhouse.v2.eval_loader import (  # noqa: E402
    filter_observation_spans_by_trace,
    get_trace,
    get_trace_session,
)
from tracer.utils.eval import (  # noqa: E402
    _MISSING,
    _find_anchor_span,
    _ordered_trace_spans,
    _process_session_mapping,
    _resolve_session_path,
)

pytestmark = pytest.mark.django_db

OWN_MARKER = "own-session-trace-marker"
OTHER_MARKER = "other-org-trace-marker"


class _SessionReader:
    """CH reader stand-in: the session's spans name both trace ids, and the CH
    ``traces`` table has neither row, so CH mode falls back to Postgres."""

    def __init__(self, trace_ids):
        self.trace_ids = [str(t) for t in trace_ids]
        self.session_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def session_trace_ids(self, project_id, session_id):
        self.session_calls.append((project_id, session_id))
        return list(self.trace_ids)

    def per_trace_root_span_start_times(self, trace_ids, project_ids=None):
        return {}

    def get_trace_row(self, trace_id, project_id=None):
        return None


@pytest.fixture
def scoped(observe_project, organization, monkeypatch):
    other_project = Project.objects.create(
        name=f"other-org-project-{uuid4()}",
        organization=Organization.objects.create(name="Other mapping organization"),
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    own_trace = Trace.objects.create(
        project=observe_project, name="own", input={"q": OWN_MARKER}
    )
    other_trace = Trace.objects.create(
        project=other_project, name="other", input={"q": OTHER_MARKER}
    )
    reader = _SessionReader([own_trace.id, other_trace.id])
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    session = TraceSession(
        id=uuid4(),
        project_id=observe_project.id,
        name="mapping-session",
        bookmarked=False,
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"session-mapping-template-{uuid4()}",
        organization=organization,
        owner=OwnerChoices.USER.value,
        config={},
    )
    return {
        "own_project": observe_project,
        "other_project": other_project,
        "own_trace": own_trace,
        "other_trace": other_trace,
        "reader": reader,
        "session": session,
        "template": template,
    }


def test_postgres_session_traces_skip_other_project_trace(scoped, settings):
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    session = scoped["session"]

    traces = _resolve_session_path(session, "traces")

    assert scoped["reader"].session_calls == [
        (str(scoped["own_project"].id), str(session.id))
    ]
    assert [str(t.id) for t in traces] == [str(scoped["own_trace"].id)]
    assert _resolve_session_path(session, "traces.1.input") is _MISSING
    transcript = _resolve_session_path(session, "transcript")
    assert OWN_MARKER in transcript
    assert OTHER_MARKER not in transcript


def test_postgres_session_mapping_returns_nothing_from_other_project(scoped, settings):
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    session = scoped["session"]
    template_id = scoped["template"].id

    resolved = _process_session_mapping(
        {"input": "traces.0.input"}, session, template_id
    )
    assert OWN_MARKER in resolved["input"]
    assert OTHER_MARKER not in resolved["input"]

    with pytest.raises(ValueError, match="not found"):
        _process_session_mapping({"input": "traces.1.input"}, session, template_id)


def test_clickhouse_fallback_get_trace_is_pinned_to_project(scoped, settings):
    # Not forced: a CH miss falls back to Postgres, which is the read under test.
    settings.EVAL_SPAN_READ_SOURCE = "clickhouse"
    other_trace = scoped["other_trace"]

    with pytest.raises(Trace.DoesNotExist):
        get_trace(str(other_trace.id), project_id=str(scoped["own_project"].id))

    # Control: the row is found in its own project.
    in_own_project = get_trace(
        str(other_trace.id), project_id=str(scoped["other_project"].id)
    )
    assert str(in_own_project.id) == str(other_trace.id)


def test_clickhouse_fallback_session_traces_skip_other_project_trace(scoped, settings):
    settings.EVAL_SPAN_READ_SOURCE = "clickhouse"
    session = scoped["session"]

    traces = _resolve_session_path(session, "traces")

    assert [str(t.id) for t in traces] == [str(scoped["own_trace"].id)]
    transcript = _resolve_session_path(session, "transcript")
    assert OWN_MARKER in transcript
    assert OTHER_MARKER not in transcript


def test_clickhouse_fallback_spans_are_pinned_to_project(scoped, settings):
    # Not forced: the stand-in reader has no span read, so the span read falls
    # back to Postgres, which is the read under test.
    settings.EVAL_SPAN_READ_SOURCE = "clickhouse"
    other_trace = scoped["other_trace"]
    ObservationSpan.objects.create(
        id=f"span_{uuid4().hex[:16]}",
        project=scoped["other_project"],
        trace=other_trace,
        name="other span",
        observation_type="llm",
        input={"q": OTHER_MARKER},
    )

    spans = filter_observation_spans_by_trace(
        str(other_trace.id), project_id=str(scoped["own_project"].id)
    )
    assert spans == []

    # Control: the span is found in its own project.
    in_own_project = filter_observation_spans_by_trace(
        str(other_trace.id), project_id=str(scoped["other_project"].id)
    )
    assert [s.name for s in in_own_project] == ["other span"]


@pytest.mark.parametrize("source", ["postgres", "clickhouse"])
def test_get_trace_session_is_pinned_to_project(scoped, settings, monkeypatch, source):
    # In ClickHouse mode no session fields are found, so the read falls back to
    # Postgres, which is the read under test in both modes.
    settings.EVAL_SPAN_READ_SOURCE = source
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_session_dict_reader."
        "resolve_session_fields",
        lambda ids, **kwargs: {},
    )
    other_session = TraceSession.objects.create(
        project=scoped["other_project"], name="other session"
    )

    with pytest.raises(TraceSession.DoesNotExist):
        get_trace_session(str(other_session.id), project=scoped["own_project"])

    # Control: the session is found in its own project.
    found = get_trace_session(str(other_session.id), project=scoped["other_project"])
    assert str(found.id) == str(other_session.id)


@pytest.mark.parametrize("source", ["postgres", "clickhouse"])
def test_get_trace_without_a_project_reads_nothing(
    scoped, settings, monkeypatch, source
):
    # With no project there is no read at all, ClickHouse or Postgres, even for
    # an id that exists.
    settings.EVAL_SPAN_READ_SOURCE = source

    reader_calls = []

    def _no_reader():
        # Recorded, not raised: get_trace catches reader errors and falls back.
        reader_calls.append(True)
        raise RuntimeError("a trace read without a project reached ClickHouse")

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _no_reader)
    for missing in (None, ""):
        with pytest.raises(Trace.DoesNotExist):
            get_trace(str(scoped["own_trace"].id), project_id=missing)
    assert reader_calls == []


def _span(project, trace, name, marker, start_time=None):
    return ObservationSpan.objects.create(
        id=f"span_{uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name=name,
        observation_type="llm",
        input={"q": marker},
        start_time=start_time,
    )


def test_postgres_trace_spans_skip_another_projects_span(scoped, settings):
    # A span stored under another project can name this project's trace id.
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    own_trace = scoped["own_trace"]
    now = timezone.now()
    _span(scoped["own_project"], own_trace, "own span", OWN_MARKER, now)
    # Earlier, so without the project filter it would sort first and anchor.
    _span(
        scoped["other_project"],
        own_trace,
        "other span",
        OTHER_MARKER,
        now - timedelta(seconds=5),
    )

    assert [s.name for s in _ordered_trace_spans(own_trace)] == ["own span"]
    assert _find_anchor_span(own_trace).name == "own span"


@pytest.mark.parametrize("source", ["postgres", "clickhouse"])
def test_trace_span_read_without_a_project_is_refused(scoped, settings, source):
    from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

    settings.EVAL_SPAN_READ_SOURCE = source
    for missing in (None, ""):
        with pytest.raises(UnscopedSpanReadError):
            filter_observation_spans_by_trace(
                str(scoped["own_trace"].id), project_id=missing
            )


def test_postgres_trace_span_read_is_pinned_to_project(scoped, settings):
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    own_trace = scoped["own_trace"]
    _span(scoped["own_project"], own_trace, "own span", OWN_MARKER)
    _span(scoped["other_project"], own_trace, "other span", OTHER_MARKER)

    spans = filter_observation_spans_by_trace(
        str(own_trace.id), project_id=str(scoped["own_project"].id)
    )
    assert [s.name for s in spans] == ["own span"]

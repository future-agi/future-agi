"""Session mapping reads only trace rows of the session's own project.

A session's trace ids come from its spans, and a client can stamp any trace id
on a span. These tests give a session in project A the id of a trace that
another organization's project B holds, and check that no read on the mapping
path returns B's trace. Both projects' data is stored on the test's TrajectDB.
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
from tracer.models.project import Project  # noqa: E402
from tracer.models.trace import Trace  # noqa: E402
from tracer.models.trace_session import TraceSession  # noqa: E402
from tracer.services.trajectdb import eval_loader  # noqa: E402
from tracer.services.trajectdb.eval_loader import (  # noqa: E402
    filter_observation_spans_by_trace,
    get_trace,
)
from tracer.services.trajectdb.span_reader import UnscopedSpanReadError  # noqa: E402
from tracer.tests._tdb_seed import seed_spans, seed_traces  # noqa: E402
from tracer.utils.eval import (  # noqa: E402
    _MISSING,
    _find_anchor_span,
    _ordered_trace_spans,
    _process_session_mapping,
    _resolve_session_path,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

OWN_MARKER = "own-session-trace-marker"
OTHER_MARKER = "other-org-trace-marker"


def _span(project, trace_id, name, marker, *, session_id=None, start_time=None):
    start = start_time or timezone.now()
    return {
        "id": f"span_{uuid4().hex[:16]}",
        "project_id": str(project.id),
        "trace_id": str(trace_id),
        "trace_session_id": session_id and str(session_id),
        "name": name,
        "observation_type": "llm",
        "input": {"q": marker},
        "start_time": start,
        "end_time": start + timedelta(seconds=1),
    }


@pytest.fixture
def scoped(observe_project, organization):
    """A session of the caller's project that names its own trace, and the id
    of a trace only the other project holds content of."""
    other_project = Project.objects.create(
        name=f"other-org-project-{uuid4()}",
        organization=Organization.objects.create(name="Other mapping organization"),
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    own_trace = Trace(
        id=uuid4(), project=observe_project, name="own", input={"q": OWN_MARKER}
    )
    other_trace = Trace(
        id=uuid4(), project=other_project, name="other", input={"q": OTHER_MARKER}
    )
    session = TraceSession(
        id=uuid4(),
        project_id=observe_project.id,
        name="mapping-session",
        bookmarked=False,
    )
    now = timezone.now()
    seed_traces([own_trace, other_trace])
    seed_spans(
        [
            _span(
                observe_project,
                own_trace.id,
                "own span",
                OWN_MARKER,
                session_id=session.id,
                start_time=now - timedelta(seconds=20),
            ),
            # The caller's own span, stamped with the other trace's id.
            _span(
                observe_project,
                other_trace.id,
                "stamped span",
                "stamped",
                session_id=session.id,
                start_time=now - timedelta(seconds=10),
            ),
            # The other project's span also names the caller's session.
            _span(
                other_project,
                other_trace.id,
                "other span",
                OTHER_MARKER,
                session_id=session.id,
                start_time=now - timedelta(seconds=30),
            ),
        ]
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
        "session": session,
        "template": template,
    }


def test_session_traces_are_the_projects_own_copies(scoped):
    session, own_project_id = scoped["session"], str(scoped["own_project"].id)

    traces = _resolve_session_path(session, "traces")

    # The stamped id is a trace of the caller's project too, with what the
    # caller's own span says, never what the other project stored under it.
    assert [str(t.id) for t in traces] == [
        str(scoped["own_trace"].id),
        str(scoped["other_trace"].id),
    ]
    assert {str(t.project_id) for t in traces} == {own_project_id}
    assert OTHER_MARKER not in str(_resolve_session_path(session, "traces.1.input"))
    assert _resolve_session_path(session, "traces.2.input") is _MISSING
    transcript = _resolve_session_path(session, "transcript")
    assert OWN_MARKER in transcript
    assert OTHER_MARKER not in transcript


def test_session_mapping_returns_nothing_from_other_project(scoped):
    session = scoped["session"]
    template_id = scoped["template"].id

    resolved = _process_session_mapping(
        {"input": "traces.0.input"}, session, template_id
    )
    assert OWN_MARKER in resolved["input"]
    assert OTHER_MARKER not in resolved["input"]

    stamped = _process_session_mapping(
        {"input": "traces.1.input"}, session, template_id
    )
    assert OTHER_MARKER not in str(stamped)
    with pytest.raises(ValueError, match="not found"):
        _process_session_mapping({"input": "traces.2.input"}, session, template_id)


def test_get_trace_is_pinned_to_project(scoped):
    own_trace = scoped["own_trace"]

    with pytest.raises(Trace.DoesNotExist):
        get_trace(str(own_trace.id), project_id=str(scoped["other_project"].id))

    # Control: the row is found in its own project.
    found = get_trace(str(own_trace.id), project_id=str(scoped["own_project"].id))
    assert str(found.id) == str(own_trace.id)
    assert found.input == {"q": OWN_MARKER}


def test_a_shared_trace_id_reads_each_projects_own_spans(scoped):
    other_trace = scoped["other_trace"]

    def names(project):
        spans = filter_observation_spans_by_trace(
            str(other_trace.id), project_id=str(project.id)
        )
        return [span.name for span in spans]

    assert names(scoped["own_project"]) == ["stamped span"]
    assert names(scoped["other_project"]) == ["other span"]


@pytest.mark.parametrize("missing", [None, ""])
def test_a_read_without_a_project_reads_nothing(scoped, monkeypatch, missing):
    """There is no read at all, even for an id that exists."""

    def _no_reader():
        raise AssertionError("a read without a project reached TrajectDB")

    monkeypatch.setattr(eval_loader, "get_reader", _no_reader)
    trace_id = str(scoped["own_trace"].id)
    with pytest.raises(Trace.DoesNotExist):
        get_trace(trace_id, project_id=missing)
    with pytest.raises(UnscopedSpanReadError):
        filter_observation_spans_by_trace(trace_id, project_id=missing)


def test_the_anchor_span_is_the_projects_own(scoped):
    # A span stored under another project can name this project's trace id.
    # Earlier, so without the project filter it would sort first and anchor.
    own_trace = scoped["own_trace"]
    seed_spans(
        [
            _span(
                scoped["other_project"],
                own_trace.id,
                "foreign span",
                OTHER_MARKER,
                start_time=timezone.now() - timedelta(minutes=5),
            )
        ]
    )

    assert [s.name for s in _ordered_trace_spans(own_trace)] == ["own span"]
    assert _find_anchor_span(own_trace).name == "own span"

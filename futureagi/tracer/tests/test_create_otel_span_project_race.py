"""The single-span OTel path keeps a trace inside the project that owns it.

``create_single_otel_span`` checks a trace id's owner, then fetches the trace
with ``get_or_create``, which looks the id up alone. A trace another project
commits between the two must still be refused, and so must a soft-deleted
trace: the span is not stored and the trace's input, output and session are
left as they were. All data here is synthetic.
"""

import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.utils import create_otel_span

pytestmark = pytest.mark.django_db

A_INPUT = {"prompt": "synthetic input of project A"}
A_OUTPUT = {"response": "synthetic output of project A"}
FOREIGN = "Trace does not belong to the resolved project"


def _payload(project, trace_id):
    """A root span with input, output and a session, sent for ``project``."""
    return {
        "trace_id": str(trace_id),
        "span_id": uuid.uuid4().hex,
        "parent_id": None,
        "name": "synthetic-root",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {
            "fi.span.kind": "CHAIN",
            "input.value": "synthetic sender input",
            "output.value": "synthetic sender output",
            "session.id": "sender-session",
        },
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }


def _send(project, user, payload):
    return create_otel_span.create_single_otel_span(
        payload,
        str(project.organization_id),
        str(user.id),
        str(project.workspace_id),
        pii_scrubbed=True,
    )


def _owned_trace(project, *, deleted=False):
    """A trace of ``project`` with known input, output and session."""
    trace = Trace.objects.create(
        project=project,
        input=A_INPUT,
        output=A_OUTPUT,
        session_id=deterministic_trace_session_id(project.id, "a-session"),
    )
    if deleted:
        trace.delete()
    return trace


def _assert_untouched(trace, owner, payload, *, deleted=False):
    current = Trace.all_objects.using("default").get(id=trace.id)
    assert current.project_id == owner.id
    assert current.deleted is deleted
    assert current.input == A_INPUT
    assert current.output == A_OUTPUT
    assert current.session_id == trace.session_id
    spans = ObservationSpan.no_workspace_objects.using("default")
    assert not spans.filter(id=payload["span_id"]).exists()
    assert not spans.filter(trace_id=trace.id).exists()


def _miss_first_lookup(monkeypatch):
    """Make the ownership lookup miss, as when another project commits the
    trace between that lookup and ``get_or_create``. Later lookups are real."""
    real = create_otel_span._trace_by_id
    calls = []

    def lookup(trace_id):
        calls.append(trace_id)
        return None if len(calls) == 1 else real(trace_id)

    monkeypatch.setattr(create_otel_span, "_trace_by_id", lookup)
    return calls


@pytest.fixture
def same_org_project(observe_project):
    return Project.objects.create(
        name="Race Project A",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def other_org_project(user):
    organization = Organization.objects.create(name="Race Other Org")
    workspace = Workspace.no_workspace_objects.create(
        name="Race Other Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    return Project.no_workspace_objects.create(
        name="Race Project A",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.mark.parametrize("owner", ["same_org_project", "other_org_project"])
def test_trace_committed_after_check_is_refused(
    request, monkeypatch, observe_project, user, owner
):
    """The ownership lookup misses; ``get_or_create`` then returns project
    A's trace, and the check after it refuses project B's span."""
    owner = request.getfixturevalue(owner)
    a_trace = _owned_trace(owner)
    payload = _payload(observe_project, a_trace.id)
    calls = _miss_first_lookup(monkeypatch)

    with pytest.raises(ValueError, match=FOREIGN):
        _send(observe_project, user, payload)

    # Only the patched lookup ran: the check after get_or_create refused.
    assert len(calls) == 1
    _assert_untouched(a_trace, owner, payload)


@pytest.mark.parametrize("owner", ["same_org_project", "other_org_project"])
def test_deleted_foreign_trace_reads_as_foreign(request, observe_project, user, owner):
    owner = request.getfixturevalue(owner)
    a_trace = _owned_trace(owner, deleted=True)
    payload = _payload(observe_project, a_trace.id)

    with pytest.raises(ValueError, match=FOREIGN):
        _send(observe_project, user, payload)

    _assert_untouched(a_trace, owner, payload, deleted=True)


def test_deleted_own_trace_is_refused(observe_project, user):
    a_trace = _owned_trace(observe_project, deleted=True)
    payload = _payload(observe_project, a_trace.id)

    with pytest.raises(ValueError, match="Trace is deleted"):
        _send(observe_project, user, payload)

    _assert_untouched(a_trace, observe_project, payload, deleted=True)
    assert Trace.all_objects.using("default").filter(id=a_trace.id).count() == 1


def test_deleted_own_trace_after_check_is_refused(monkeypatch, observe_project, user):
    """A deleted row is returned by ``get_or_create`` (not recreated on its
    id) and refused by the check after it."""
    a_trace = _owned_trace(observe_project, deleted=True)
    payload = _payload(observe_project, a_trace.id)
    calls = _miss_first_lookup(monkeypatch)

    with pytest.raises(ValueError, match="Trace is deleted"):
        _send(observe_project, user, payload)

    assert len(calls) == 1
    _assert_untouched(a_trace, observe_project, payload, deleted=True)
    assert Trace.all_objects.using("default").filter(id=a_trace.id).count() == 1


def test_own_live_trace_is_still_used(observe_project, user):
    a_trace = _owned_trace(observe_project)
    payload = _payload(observe_project, a_trace.id)

    span = _send(observe_project, user, payload)

    assert str(span.trace_id) == str(a_trace.id)
    current = Trace.objects.using("default").get(id=a_trace.id)
    assert current.input == "synthetic sender input"
    assert current.output == "synthetic sender output"
    assert current.session_id == deterministic_trace_session_id(
        observe_project.id, "sender-session"
    )

"""Bulk OTLP ingestion keeps a trace inside the project that owns it.

A batch whose span names a trace id that another project already owns must not
attach the span to that trace or overwrite the trace's input, output or
session. ``create_single_otel_span`` refuses such a span ("Trace does not
belong to the resolved project"); the bulk activity skips it, logs counts and
stores the rest of the batch. A span naming a soft-deleted trace, of any
project, is skipped the same way: the deleted row is neither edited nor
created again on its id. All data here is synthetic.
"""

import inspect
import json
import uuid
from unittest.mock import Mock

import pytest
from django.test import override_settings
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET, assert_collision_logged
from tracer.utils import trace_ingestion

pytestmark = pytest.mark.django_db

A_INPUT = {"prompt": "synthetic input of project A"}
A_OUTPUT = {"response": "synthetic output of project A"}
BATCH_INPUT = {"prompt": "synthetic batch input"}
BATCH_OUTPUT = {"response": "synthetic batch output"}


def _attr(key, value):
    return {"key": key, "value": {"string_value": value}}


def _span_id():
    return uuid.uuid4().hex[:16]


def _span(trace_id, span_id, *, parent=None, session=None):
    attrs = [
        _attr("fi.span.kind", "CHAIN"),
        _attr("input.value", json.dumps(BATCH_INPUT)),
        _attr("output.value", json.dumps(BATCH_OUTPUT)),
    ]
    if session:
        attrs.append(_attr("session.id", session))
    span = {
        "trace_id": trace_id.hex,
        "span_id": span_id,
        "name": "synthetic-span",
        "start_time_unix_nano": 1_750_000_000_000_000_000,
        "end_time_unix_nano": 1_750_000_000_001_000_000,
        "attributes": attrs,
    }
    if parent:
        span["parent_span_id"] = parent
    return span


def _run_batch(monkeypatch, project, user, spans):
    """Run the real activity body on one OTLP batch for ``project``."""
    resource = {
        "attributes": [
            _attr("project_name", project.name),
            _attr("project_type", "observe"),
        ]
    }
    payload = json.dumps(
        {"resource_spans": [{"resource": resource, "scope_spans": [{"spans": spans}]}]}
    ).encode()
    monkeypatch.setattr(
        trace_ingestion.payload_storage, "retrieve", lambda key: payload
    )
    emit = Mock()
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", emit)
    inspect.unwrap(trace_ingestion.bulk_create_observation_span_task)(
        "scope-test",
        str(project.organization_id),
        str(user.pk),
        str(project.workspace_id),
    )
    return emit


def _owned_trace(project):
    """A project A trace with known input, output and session."""
    return Trace.objects.create(
        project=project,
        input=A_INPUT,
        output=A_OUTPUT,
        session_id=deterministic_trace_session_id(project.id, "a-session"),
    )


def _spans():
    return ObservationSpan.no_workspace_objects.using("default")


def _assert_untouched(trace, owner):
    current = Trace.objects.using("default").get(id=trace.id)
    assert current.project_id == owner.id
    assert current.input == A_INPUT
    assert current.output == A_OUTPUT
    assert current.session_id == trace.session_id
    assert not _spans().filter(trace_id=trace.id).exists()


def _miss_first_lookup(monkeypatch):
    """Make the first by-id lookup miss, as when another worker creates the
    trace between this batch's lookup and its COPY. Later lookups are real."""
    real = trace_ingestion._traces_by_id
    calls = []

    def lookup(trace_ids):
        calls.append(list(trace_ids))
        return {} if len(calls) == 1 else real(trace_ids)

    monkeypatch.setattr(trace_ingestion, "_traces_by_id", lookup)
    return calls


@pytest.fixture
def same_org_project(observe_project):
    return Project.objects.create(
        name="Scope Project B",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def other_org_project(user):
    organization = Organization.objects.create(name="Scope Other Org")
    workspace = Workspace.no_workspace_objects.create(
        name="Scope Other Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    return Project.no_workspace_objects.create(
        name="Scope Project B",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.mark.parametrize("project_b", ["same_org_project", "other_org_project"])
def test_foreign_project_batch_leaves_owned_trace_untouched(
    request, monkeypatch, observe_project, user, project_b
):
    project_b = request.getfixturevalue(project_b)
    a_trace = _owned_trace(observe_project)
    fresh_trace_id = uuid.uuid4()
    root, child, kept = _span_id(), _span_id(), _span_id()

    emit = _run_batch(
        monkeypatch,
        project_b,
        user,
        [
            _span(a_trace.id, root, session="b-session"),
            _span(a_trace.id, child, parent=root, session="b-session"),
            _span(fresh_trace_id, kept, session="b-session"),
        ],
    )

    _assert_untouched(a_trace, observe_project)
    assert not _spans().filter(id__in=[root, child]).exists()
    # The span naming a trace of its own project is still stored.
    kept_span = _spans().get(id=kept)
    assert kept_span.trace_id == fresh_trace_id
    assert kept_span.project_id == project_b.id
    fresh = Trace.objects.using("default").get(id=fresh_trace_id)
    assert fresh.project_id == project_b.id
    assert emit.call_args.kwargs["num_spans"] == 1
    assert emit.call_args.kwargs["num_traces"] == 1


@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["plain", "keyed"])
def test_json_batch_refuses_reserved_ids_before_decoding_or_dropping_links(
    monkeypatch, observe_project, user, secret
):
    trace = uuid.uuid4()
    literal = "<ENTITY:012345abcdef>" if secret else "<ENTITY>"
    keep = _span_id()
    linked = _span(trace, _span_id())
    linked["links"] = [{"span_id": literal, "trace_id": trace.hex}]
    spans = [
        linked,
        _span(trace, literal),
        _span(trace, _span_id(), parent=literal),
        _span(trace, keep),
    ]
    with override_settings(ID_TOKEN_SECRET=secret), capture_logs() as logs:
        emit = _run_batch(monkeypatch, observe_project, user, spans)
    assert_collision_logged(logs, observe_project, literal, count=3)
    assert _spans().get(trace_id=trace).id == keep
    assert emit.call_args.kwargs["num_spans"] == 1


def test_same_project_batch_reuses_and_updates_trace(
    monkeypatch, observe_project, user
):
    a_trace = _owned_trace(observe_project)
    root, child = _span_id(), _span_id()

    emit = _run_batch(
        monkeypatch,
        observe_project,
        user,
        [
            _span(a_trace.id, root, session="a-next-session"),
            _span(a_trace.id, child, parent=root),
        ],
    )

    assert Trace.objects.using("default").filter(id=a_trace.id).count() == 1
    current = Trace.objects.using("default").get(id=a_trace.id)
    assert current.project_id == observe_project.id
    assert current.input == BATCH_INPUT
    assert current.output == BATCH_OUTPUT
    assert current.session_id == deterministic_trace_session_id(
        observe_project.id, "a-next-session"
    )
    stored = set(_spans().filter(trace_id=a_trace.id).values_list("id", flat=True))
    assert stored == {root, child}
    assert emit.call_args.kwargs["num_spans"] == 2
    assert emit.call_args.kwargs["num_traces"] == 1


@pytest.mark.parametrize("project_b", ["same_org_project", "other_org_project"])
def test_race_refetch_returns_the_real_owner(
    request, monkeypatch, observe_project, project_b
):
    """The COPY collides with project A's row; the read-back returns that row
    (still owned by A), never a project B stand-in, and still creates the ids
    nobody held."""
    project_b = request.getfixturevalue(project_b)
    a_trace = _owned_trace(observe_project)
    fresh_trace_id = uuid.uuid4()
    calls = _miss_first_lookup(monkeypatch)

    traces = trace_ingestion._fetch_or_create_traces(
        [
            {"trace": str(a_trace.id), "project": project_b},
            {"trace": str(fresh_trace_id), "project": project_b},
        ]
    )

    assert len(calls) == 2
    assert traces[a_trace.id].project_id == observe_project.id
    assert traces[fresh_trace_id].project_id == project_b.id
    fresh = Trace.objects.using("default").get(id=fresh_trace_id)
    assert fresh.project_id == project_b.id
    _assert_untouched(a_trace, observe_project)


@pytest.mark.parametrize("project_b", ["same_org_project", "other_org_project"])
def test_race_path_does_not_reuse_foreign_trace(
    request, monkeypatch, observe_project, user, project_b
):
    project_b = request.getfixturevalue(project_b)
    a_trace = _owned_trace(observe_project)
    root = _span_id()
    calls = _miss_first_lookup(monkeypatch)

    emit = _run_batch(
        monkeypatch,
        project_b,
        user,
        [_span(a_trace.id, root, session="b-session")],
    )

    assert len(calls) == 2
    _assert_untouched(a_trace, observe_project)
    assert not _spans().filter(id=root).exists()
    assert emit.call_args.kwargs["num_spans"] == 0
    assert emit.call_args.kwargs["num_traces"] == 0


def test_race_path_still_reuses_own_project_trace(monkeypatch, observe_project, user):
    """After the collision, a row the batch's own project owns is reused."""
    a_trace = _owned_trace(observe_project)
    root, child = _span_id(), _span_id()
    calls = _miss_first_lookup(monkeypatch)

    emit = _run_batch(
        monkeypatch,
        observe_project,
        user,
        [
            _span(a_trace.id, root, session="a-next-session"),
            _span(a_trace.id, child, parent=root),
        ],
    )

    assert len(calls) == 2
    assert Trace.objects.using("default").filter(id=a_trace.id).count() == 1
    current = Trace.objects.using("default").get(id=a_trace.id)
    assert current.input == BATCH_INPUT
    assert current.output == BATCH_OUTPUT
    assert current.session_id == deterministic_trace_session_id(
        observe_project.id, "a-next-session"
    )
    stored = set(_spans().filter(trace_id=a_trace.id).values_list("id", flat=True))
    assert stored == {root, child}
    assert emit.call_args.kwargs["num_spans"] == 2


def _deleted_trace(project):
    """A soft-deleted trace of ``project`` with known input, output, session."""
    trace = _owned_trace(project)
    trace.delete()
    return trace


def _assert_deleted_untouched(trace, owner):
    """Still one deleted row on this id, as it was, with no span attached."""
    rows = Trace.all_objects.using("default").filter(id=trace.id)
    assert rows.count() == 1
    current = rows.get()
    assert current.deleted is True
    assert current.project_id == owner.id
    assert current.input == A_INPUT
    assert current.output == A_OUTPUT
    assert current.session_id == trace.session_id
    assert not _spans().filter(trace_id=trace.id).exists()


def _deleted_trace_batch(monkeypatch, observe_project, user, foreign_owner):
    """Run one ``observe_project`` batch: a live root and child on a new
    trace, plus root and child spans (with input, output and a session) on a
    deleted trace of ``foreign_owner`` and one of ``observe_project``."""
    own_deleted = _deleted_trace(observe_project)
    foreign_deleted = _deleted_trace(foreign_owner)
    fresh_trace_id = uuid.uuid4()
    root, child = _span_id(), _span_id()
    skipped = [_span_id() for _ in range(4)]

    emit = _run_batch(
        monkeypatch,
        observe_project,
        user,
        [
            _span(fresh_trace_id, root, session="a-next-session"),
            _span(foreign_deleted.id, skipped[0], session="a-next-session"),
            _span(foreign_deleted.id, skipped[1], parent=skipped[0]),
            _span(own_deleted.id, skipped[2], session="a-next-session"),
            _span(own_deleted.id, skipped[3], parent=skipped[2]),
            _span(fresh_trace_id, child, parent=root),
        ],
    )

    stored = set(_spans().filter(trace_id=fresh_trace_id).values_list("id", flat=True))
    assert stored == {root, child}
    fresh = Trace.objects.using("default").get(id=fresh_trace_id)
    assert fresh.project_id == observe_project.id
    assert fresh.input == BATCH_INPUT
    assert not _spans().filter(id__in=skipped).exists()
    _assert_deleted_untouched(foreign_deleted, foreign_owner)
    _assert_deleted_untouched(own_deleted, observe_project)
    assert emit.call_args.kwargs["num_spans"] == 2
    assert emit.call_args.kwargs["num_traces"] == 1


@pytest.mark.parametrize("project_b", ["same_org_project", "other_org_project"])
def test_deleted_traces_are_skipped_not_fatal(
    request, monkeypatch, observe_project, user, project_b
):
    """Spans naming a deleted trace, of another project or of the batch's
    own, are skipped; the rest of the batch is stored and nothing raises."""
    project_b = request.getfixturevalue(project_b)
    _deleted_trace_batch(monkeypatch, observe_project, user, project_b)


@pytest.mark.parametrize("project_b", ["same_org_project", "other_org_project"])
def test_race_path_skips_deleted_traces(
    request, monkeypatch, observe_project, user, project_b
):
    """The first lookup misses, so the COPY collides with the deleted rows'
    ids. The read-back returns those rows (not new ones) and their spans are
    skipped."""
    project_b = request.getfixturevalue(project_b)
    calls = _miss_first_lookup(monkeypatch)

    _deleted_trace_batch(monkeypatch, observe_project, user, project_b)

    assert len(calls) == 2


def test_lookup_returns_deleted_rows(observe_project):
    """Deleted rows are found, so no batch creates them again on their id."""
    deleted = _deleted_trace(observe_project)
    fresh_trace_id = uuid.uuid4()

    traces = trace_ingestion._fetch_or_create_traces(
        [
            {"trace": str(deleted.id), "project": observe_project},
            {"trace": str(fresh_trace_id), "project": observe_project},
        ]
    )

    assert traces[deleted.id].deleted is True
    assert traces[fresh_trace_id].deleted is False
    _assert_deleted_untouched(deleted, observe_project)

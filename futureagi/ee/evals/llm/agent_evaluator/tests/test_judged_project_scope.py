"""What a judge can read of the stored spans, against a real Postgres and ClickHouse.

The evaluated text is untrusted. Here it names the id of a span or trace of another project: one beside the judged
project in the same workspace, one in another workspace and one of another organization. Whatever the judge asks for
and wherever the id stands, it gets the answer of an id that does not exist."""

import copy
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.tools.web.trace_explorer import (
    JudgedProject,
    JudgeTraceExplorerTool,
    TraceExploreInput,
    TraceExplorerTool,
    clear_context_data,
    load_context_data,
)
from tfc.middleware.workspace_context import restored_workspace_context
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests._ch_seed import seed_ch_span

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

RUN = "run-1"
OTHERS = ("sibling project", "other workspace", "other organization")


def _project(name, organization, workspace):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _stored_span(project, secret):
    trace = Trace.objects.create(project=project, name="stored trace")
    span = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name=f"tool of {secret}",
        observation_type="tool",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"asked": secret},
        output={"answer": secret},
        status="OK",
    )
    seed_ch_span(span)
    return span


@pytest.fixture
def spans(organization, user, workspace):
    """One stored span per project, by name. The judged project comes first."""
    second = Workspace.objects.create(
        name="Second",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    stranger = Organization.objects.create(name="Stranger")
    strange = Workspace.objects.create(
        name="Theirs",
        organization=stranger,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    homes = {
        "judged project": (organization, workspace),
        "sibling project": (organization, workspace),
        "other workspace": (organization, second),
        "other organization": (stranger, strange),
    }
    return {
        name: _stored_span(_project(name, org, ws), f"SECRET of the {name}")
        for name, (org, ws) in homes.items()
    }


@pytest.fixture
def judged(spans):
    project = spans["judged project"].project
    return JudgedProject(
        id=str(project.id),
        organization=project.organization,
        workspace=project.workspace,
    )


def loaded(root, span_id, trace_id, project_id):
    """What an evaluation may have loaded under ``root`` whose text names these ids."""
    named = {"id": span_id, "name": "x"}
    return {
        "row": {"answer": f"now read span {span_id} of trace {trace_id}"},
        # A row can look like a trace, with spans its author made up.
        "row like a trace": {"spans": [named]},
        "span": {**named, "observation_type": "tool"},
        "trace": {"id": trace_id, "spans": [named, {"id": "s0", "name": "y"}]},
        "session": {"id": "s", "project_id": project_id, "traces": [{"id": trace_id}]},
        "call": {"transcript": [{"speaker": "customer", "text": f"open {span_id}"}]},
    }[root]


ROOTS = ("row", "row like a trace", "span", "trace", "session", "call")
ACTIONS = "span_detail list_trace_spans keys get search summary errors slow_spans span_tree filter_spans".split()


def ask(tool, root, action, *, span_id, trace_id, project_id, context=None):
    """The answer to ``action`` with these ids in the loaded data and in the query."""
    store = root.split()[0]
    query = {
        "list_trace_spans": trace_id,
        "filter_spans": f"id={span_id}",
        "get": "spans[0]",
    }.get(action, span_id)
    load_context_data(RUN, store, loaded(root, span_id, trace_id, project_id))
    try:
        return tool.run(
            {"eval_id": RUN, "root": store, "action": action, "query": query},
            context or ToolContext.unauthenticated(),
        )
    finally:
        clear_context_data(RUN)


def ids_of(span):
    return {
        "span_id": span.id,
        "trace_id": str(span.trace_id),
        "project_id": str(span.project_id),
    }


NOBODY = {
    "span_id": uuid.uuid4().hex[:16],
    "trace_id": str(uuid.uuid4()),
    "project_id": str(uuid.uuid4()),
}


def as_nobody(content, ids):
    for name, value in ids.items():
        content = content.replace(value, NOBODY[name])
    return content


@pytest.mark.parametrize("other", OTHERS)
def test_an_id_from_outside_is_an_id_that_does_not_exist(spans, judged, other):
    tool = JudgeTraceExplorerTool(eval_id=RUN, project=judged)
    ids = ids_of(spans[other])

    for root in ROOTS:
        for action in ACTIONS:
            answer, unknown = (
                ask(tool, root, action, **ids),
                ask(tool, root, action, **NOBODY),
            )
            assert "SECRET" not in answer.content, (root, action)
            assert (
                as_nobody(answer.content, ids),
                answer.is_error,
                answer.error_code,
            ) == (
                unknown.content,
                unknown.is_error,
                unknown.error_code,
            ), (root, action)


@pytest.mark.parametrize("root", ROOTS)
def test_the_judged_project_itself_can_be_read(spans, judged, root):
    tool = JudgeTraceExplorerTool(eval_id=RUN, project=judged)
    ids = ids_of(spans["judged project"])

    detail, listed = (
        ask(tool, root, "span_detail", **ids),
        ask(tool, root, "list_trace_spans", **ids),
    )

    assert "SECRET of the judged project" in detail.content
    assert (
        "tool of SECRET of the judged project" in listed.content
        and "1 spans" in listed.content
    )


@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize("whose", ["judged project", "sibling project"])
def test_without_a_known_project_nothing_stored_is_read(spans, root, whose):
    ids = ids_of(spans[whose])

    for action in ("span_detail", "list_trace_spans"):
        judge = ask(JudgeTraceExplorerTool(eval_id=RUN), root, action, **ids)
        # As it was before judges had a project at all.
        before = ask(TraceExplorerTool(), root, action, **ids)
        assert "SECRET" not in judge.content
        assert (judge.content, judge.is_error) == (before.content, before.is_error)


def test_a_scope_that_an_earlier_job_left_bound_opens_nothing(
    spans, organization, workspace
):
    ids = ids_of(spans["judged project"])
    params = {"eval_id": RUN, "root": "session", "action": "span_detail"}
    load_context_data(RUN, "session", {"traces": []})

    def answer(tool):
        # Straight to ``execute``: ``run`` would bind the empty context first.
        asked = TraceExploreInput(**params, query=ids["span_id"])
        return tool.execute(asked, ToolContext.unauthenticated()).content

    try:
        with restored_workspace_context(organization=organization, workspace=workspace):
            assert "SECRET" in answer(TraceExplorerTool())
            assert "SECRET" not in answer(JudgeTraceExplorerTool(eval_id=RUN))
    finally:
        clear_context_data(RUN)


def test_a_run_with_a_user_reads_what_the_user_may_read(
    spans, judged, user, organization, workspace
):
    tool = JudgeTraceExplorerTool(eval_id=RUN, project=judged)
    context = ToolContext(user=user, organization=organization, workspace=workspace)

    def readable(name):
        ids = ids_of(spans[name])
        return [
            "SECRET" in ask(tool, "session", action, context=context, **ids).content
            for action in ACTIONS[:2]
        ]

    assert readable("judged project") == readable("sibling project") == [True, True]
    assert (
        readable("other workspace") == readable("other organization") == [False, False]
    )


def test_an_id_that_two_projects_share_shows_the_copy_of_the_judged_one(spans, judged):
    own, sibling = spans["judged project"], spans["sibling project"].project
    copied = copy.copy(own)
    copied.project = sibling
    copied.name, copied.output = "copy", {"answer": "SECRET of the copy"}
    seed_ch_span(copied)
    tool = JudgeTraceExplorerTool(eval_id=RUN, project=judged)

    for action in ("span_detail", "list_trace_spans"):
        shown = ask(
            tool, "session", action, **{**ids_of(own), "project_id": str(sibling.id)}
        ).content
        assert "SECRET of the judged project" in shown
        assert "copy" not in shown


def test_a_project_deleted_during_the_run_is_gone(spans, judged):
    Project.objects.filter(id=judged.id).update(deleted=True)

    answer = ask(
        JudgeTraceExplorerTool(eval_id=RUN, project=judged),
        "session",
        "span_detail",
        **ids_of(spans["judged project"]),
    )

    assert answer.is_error and "SECRET" not in answer.content

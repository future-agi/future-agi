"""Exercise playground trace injection against the PG and ClickHouse stores."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from model_hub.views import separate_evals as playground
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests._ch_seed import seed_ch_span, seed_ch_trace
from tracer.utils.eval import build_trace_context

pytestmark = pytest.mark.django_db


@pytest.fixture
def projects(organization, workspace):
    def create(org, ws=None):
        return Project.objects.create(
            name=f"playground-{uuid4()}",
            organization=org,
            workspace=ws,
            model_type="GenerativeLLM",
            trace_type="observe",
        )

    return create(organization, workspace), create(
        Organization.objects.create(name="Other organization")
    )


@pytest.fixture
def preview(auth_client, monkeypatch):
    template = SimpleNamespace(config={}, model=None)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", lambda *a, **k: template
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "model-free capture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)
    template_id = str(uuid4())

    def post(trace_id):
        run_eval.reset_mock()
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": template_id,
                "trace_id": str(trace_id),
                "model": "",
                "config": {"data_injection": {"trace_context": True}},
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        run_eval.assert_called_once()
        return response.data, run_eval.call_args.kwargs["trace_context"]

    return post


def _seed_span(project, trace_id, start, name, tokens):
    span_id = str(uuid4())
    seed_ch_span(
        {
            "id": span_id,
            "project_id": str(project.id),
            "trace_id": str(trace_id),
            "name": name,
            "status": "ERROR",
            "status_message": "span failure",
            "observation_type": "llm",
            "model": "test-model",
            "start_time": start,
            "end_time": start + timedelta(seconds=1),
            "latency_ms": 1000,
            "total_tokens": tokens,
            "cost": 0.25,
        }
    )
    return span_id


@pytest.mark.parametrize("source", ["clickhouse", "postgres"])
def test_preview_injects_project_scoped_trace_context(preview, projects, source):
    own, other = projects
    start = datetime.now(UTC).replace(microsecond=0)
    trace = Trace(
        project=own,
        session_id=uuid4(),
        name="Trace from " + source,
        metadata={"source": source},
        tags=["playground"],
        input={"query": "hello"},
        output=["reply"],
        error={"message": "failed"},
        created_at=start,
    )
    if source == "postgres":
        # No curated CH trace row: the original PG metadata must still be used.
        trace.save()
    else:
        seed_ch_trace(trace)
        assert not Trace.objects.filter(pk=trace.id).exists()

    span_id = _seed_span(own, trace.id, start, "own span", 7)
    # A later span shares the trace ID but belongs to an inaccessible project.
    _seed_span(other, trace.id, start + timedelta(seconds=3), "other span", 99)

    _, context = preview(trace.id)
    assert context is not None
    # The span input/output digest is additive; only the caller's span is in it.
    span_io = context.pop("span_io")
    assert [e["span_id"] for e in span_io["entries"]] == [span_id]
    assert span_io["spans_omitted"] == 0
    # Both stores must retain the PG payload contract, including decoded JSON.
    assert (
        datetime.fromisoformat(context["created_at"]).replace(tzinfo=UTC)
        == trace.created_at
    )
    assert datetime.fromisoformat(context["start_time"]).replace(tzinfo=UTC) == start
    assert datetime.fromisoformat(context["end_time"]).replace(
        tzinfo=UTC
    ) == start + timedelta(seconds=1)
    assert {
        k: v
        for k, v in context.items()
        if k not in {"created_at", "start_time", "end_time"}
    } == {
        "id": str(trace.id),
        "project_id": str(own.id),
        "name": trace.name,
        "session_id": str(trace.session_id),
        "metadata": trace.metadata,
        "tags": trace.tags,
        "input": trace.input,
        "output": trace.output,
        "error": trace.error,
        "span_count": 1,
        "error_count": 1,
        "total_tokens": 7,
        "total_cost": 0.25,
        "total_latency_ms": 1000,
        "spans": [
            {
                "id": span_id,
                "name": "own span",
                "observation_type": "llm",
                "status": "ERROR",
                "status_message": "span failure",
                "latency_ms": 1000,
                "model": "test-model",
                "total_tokens": 7,
                "cost": 0.25,
                "parent_span_id": None,
            }
        ],
    }


@pytest.fixture
def other_workspace_project(organization, user):
    """A project of the caller's organization in a workspace the caller's
    request is not bound to."""
    from accounts.models.workspace import Workspace

    other_workspace = Workspace.objects.create(
        name=f"Other workspace {uuid4()}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return Project.objects.create(
        name=f"playground-other-ws-{uuid4()}",
        organization=organization,
        workspace=other_workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.mark.parametrize("source", ["clickhouse", "postgres"])
def test_trace_of_another_workspace_sends_no_context_to_the_judge(
    preview, other_workspace_project, source
):
    """A request bound to one workspace names a trace held by another
    workspace of the same organization: no trace context is built and none
    of its span input/output reaches the judge, as for an unknown trace.
    ``Trace`` has no workspace of its own, so the Postgres row is the case
    the lookup must scope by the workspace's projects."""
    tool_output = f"other-workspace-tool-output-{uuid4()}"
    start = datetime.now(UTC).replace(microsecond=0)
    trace = Trace(project=other_workspace_project, name="Other workspace trace")
    if source == "postgres":
        trace.save()
    else:
        seed_ch_trace(trace)
    seed_ch_span(
        {
            "id": str(uuid4()),
            "project_id": str(other_workspace_project.id),
            "trace_id": str(trace.id),
            "name": "lookup_order",
            "status": "OK",
            "observation_type": "tool",
            "start_time": start,
            "end_time": start + timedelta(seconds=1),
            "latency_ms": 1000,
            "input": '{"order": "o-1"}',
            "output": tool_output,
        }
    )

    missing_response, missing_context = preview(uuid4())
    response, context = preview(trace.id)

    assert context is missing_context is None
    assert response == missing_response
    assert tool_output not in repr(playground.run_eval_func.call_args)


def test_preview_foreign_trace_is_indistinguishable_from_missing(preview, projects):
    _, other = projects
    foreign = Trace(project=other, name="Foreign trace")
    seed_ch_trace(foreign)
    _seed_span(other, foreign.id, datetime.now(UTC), "Foreign span", 21)

    missing_response, missing_context = preview(uuid4())
    foreign_response, foreign_context = preview(foreign.id)
    assert foreign_context is missing_context is None
    assert foreign_response == missing_response


def _seed_usage_span(
    project,
    trace_id,
    start,
    *,
    span_id=None,
    parent_span_id="",
    name="chat",
    observation_type="llm",
    total_tokens=120,
    prompt_tokens=100,
    completion_tokens=20,
    cost=0.25,
    span_attributes=None,
):
    resolved_id = span_id or str(uuid4())
    seed_ch_span(
        {
            "id": resolved_id,
            "project_id": str(project.id),
            "trace_id": str(trace_id),
            "parent_span_id": parent_span_id,
            "name": name,
            "status": "OK",
            "status_message": "",
            "observation_type": observation_type,
            "model": "test-model",
            "start_time": start,
            "end_time": start + timedelta(seconds=1),
            "latency_ms": 1000,
            "total_tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost": cost,
            "span_attributes": span_attributes or {},
        }
    )
    return resolved_id


@pytest.mark.parametrize(
    "shape,expected_spans,expected_tokens,expected_cost",
    [
        ("pydantic-repeated-parent", 3, 240, 0.5),
        ("genai-invoke-agent-descendants", 4, 240, 0.5),
        ("explicit-nonadditive-with-llm", 2, 120, 0.25),
        ("explicit-nonadditive-only", 1, 0, 0),
        ("unequal-parent-stays-additive", 2, 320, 0.65),
        ("parent-only-stays-additive", 1, 120, 0.25),
        ("independent-sibling-stays-additive", 2, 240, 0.5),
    ],
)
def test_preview_trace_context_excludes_summarising_parent_totals(
    preview, projects, shape, expected_spans, expected_tokens, expected_cost
):
    own, _ = projects
    start = datetime.now(UTC).replace(microsecond=0)
    trace = Trace.objects.create(project=own, name=f"Trace {shape}", created_at=start)

    if shape == "pydantic-repeated-parent":
        parent_id = _seed_usage_span(
            own,
            trace.id,
            start,
            name="pydantic_ai.agent.run",
            observation_type="agent",
            total_tokens=240,
            prompt_tokens=200,
            completion_tokens=40,
            cost=0.5,
        )
        _seed_usage_span(
            own, trace.id, start + timedelta(seconds=1), parent_span_id=parent_id
        )
        _seed_usage_span(
            own, trace.id, start + timedelta(seconds=2), parent_span_id=parent_id
        )
    elif shape == "genai-invoke-agent-descendants":
        wrapper_id = _seed_usage_span(
            own,
            trace.id,
            start,
            name="invoke_agent",
            observation_type="agent",
            total_tokens=240,
            prompt_tokens=200,
            completion_tokens=40,
            cost=0.5,
            span_attributes={"gen_ai.operation.name": "invoke_agent"},
        )
        chain_id = _seed_usage_span(
            own,
            trace.id,
            start + timedelta(seconds=1),
            parent_span_id=wrapper_id,
            name="agent_loop",
            observation_type="chain",
            total_tokens=0,
            prompt_tokens=0,
            completion_tokens=0,
            cost=0.0,
        )
        _seed_usage_span(
            own, trace.id, start + timedelta(seconds=2), parent_span_id=chain_id
        )
        _seed_usage_span(
            own, trace.id, start + timedelta(seconds=3), parent_span_id=chain_id
        )
    elif shape in {"explicit-nonadditive-with-llm", "explicit-nonadditive-only"}:
        _seed_usage_span(
            own,
            trace.id,
            start,
            name="invoke_agent",
            observation_type="agent",
            total_tokens=900,
            prompt_tokens=700,
            completion_tokens=200,
            cost=1.5,
            span_attributes={
                "fi.usage.contribution": "none",
                "fi.usage.scope": "turn",
            },
        )
        if shape == "explicit-nonadditive-with-llm":
            _seed_usage_span(own, trace.id, start + timedelta(seconds=1))
    elif shape == "unequal-parent-stays-additive":
        parent_id = _seed_usage_span(
            own,
            trace.id,
            start,
            name="pydantic_ai.agent.run",
            observation_type="agent",
            total_tokens=200,
            prompt_tokens=160,
            completion_tokens=40,
            cost=0.4,
        )
        _seed_usage_span(
            own, trace.id, start + timedelta(seconds=1), parent_span_id=parent_id
        )
    elif shape == "parent-only-stays-additive":
        _seed_usage_span(
            own,
            trace.id,
            start,
            name="invoke_agent",
            observation_type="agent",
            span_attributes={"gen_ai.operation.name": "invoke_agent"},
        )
    elif shape == "independent-sibling-stays-additive":
        _seed_usage_span(
            own,
            trace.id,
            start,
            name="invoke_agent",
            observation_type="agent",
            span_attributes={"gen_ai.operation.name": "invoke_agent"},
        )
        _seed_usage_span(own, trace.id, start + timedelta(seconds=1))

    _, context = preview(trace.id)
    assert context is not None
    assert context["span_count"] == expected_spans
    assert len(context["spans"]) == expected_spans
    assert context["total_tokens"] == expected_tokens
    assert context["total_cost"] == expected_cost
    assert context["total_tokens"] == build_trace_context(trace)["total_tokens"]


def test_additive_trace_usage_spans_keeps_same_id_llm_and_span_attributes():
    shared_id = str(uuid4())
    wrapper = SimpleNamespace(
        id=shared_id,
        parent_span_id="",
        name="pydantic_ai.agent.run",
        observation_type="agent",
        total_tokens=120,
        prompt_tokens=100,
        completion_tokens=20,
        cost=0.25,
        span_attributes={},
    )
    child = SimpleNamespace(
        id=str(uuid4()),
        parent_span_id=shared_id,
        name="chat",
        observation_type="llm",
        total_tokens=120,
        prompt_tokens=100,
        completion_tokens=20,
        cost=0.25,
        span_attributes={},
    )
    colliding_llm = SimpleNamespace(
        id=shared_id,
        parent_span_id="",
        name="chat",
        observation_type="llm",
        total_tokens=50,
        prompt_tokens=40,
        completion_tokens=10,
        cost=0.1,
        span_attributes={},
    )
    nonadditive = SimpleNamespace(
        id=str(uuid4()),
        parent_span_id="",
        name="turn",
        observation_type="agent",
        total_tokens=900,
        prompt_tokens=700,
        completion_tokens=200,
        cost=1.5,
        span_attributes={"fi.usage.contribution": "none"},
    )

    kept = playground._additive_trace_usage_spans(
        [wrapper, child, colliding_llm, nonadditive]
    )
    assert kept == [child, colliding_llm]

"""Built-in agent evaluators run their tools in the run's scope.

System templates have no organization or workspace, so the evaluator's tool
context has to come from the run that was authorized, not from the template.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from evaluations.engine.instance import prepare_eval_config


def _agent_template(organization=None, workspace=None):
    return SimpleNamespace(
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Judge {{conversation}}",
            "output": "Pass/Fail",
            "agent_mode": "agent",
        },
        choice_scores={},
        choices=[],
        pass_threshold=0.5,
        multi_choice=False,
        organization=organization,
        workspace=workspace,
    )


def _scope(template, **kwargs):
    config, _ = prepare_eval_config(
        eval_template=template, config={}, model="turing_large", **kwargs
    )
    return config["organization_id"], config["workspace_id"]


def test_system_template_takes_the_run_scope():
    scope = _scope(_agent_template(), organization_id="org-run", workspace_id="ws-run")
    assert scope == ("org-run", "ws-run")


def test_user_template_takes_the_run_workspace_over_its_own():
    template = _agent_template(
        SimpleNamespace(id="org-run"), SimpleNamespace(id="ws-template")
    )
    scope = _scope(template, organization_id="org-run", workspace_id="ws-run")
    assert scope == ("org-run", "ws-run")


def test_template_scope_is_the_fallback_without_run_ids():
    template = _agent_template(SimpleNamespace(id="org-t"), SimpleNamespace(id="ws-t"))
    assert _scope(template) == ("org-t", "ws-t")
    assert _scope(_agent_template()) == (None, None)


def test_template_workspace_is_not_reused_in_another_organization(monkeypatch):
    monkeypatch.setattr(
        "evaluations.engine.instance._default_workspace_id",
        lambda organization_id: f"default-of-{organization_id}",
    )
    template = _agent_template(SimpleNamespace(id="org-t"), SimpleNamespace(id="ws-t"))
    assert _scope(template, organization_id="org-run") == (
        "org-run",
        "default-of-org-run",
    )
    assert _scope(template, organization_id="org-t") == ("org-t", "ws-t")


def test_no_default_workspace_keeps_tools_off(monkeypatch):
    monkeypatch.setattr(
        "evaluations.engine.instance._default_workspace_id",
        lambda organization_id: None,
    )
    assert _scope(_agent_template(), organization_id="org-run") == (None, None)


def _fake_span(project, span_id, output):
    full = {
        "id": span_id,
        "trace": "trace-1",
        "name": "assistant turn",
        "observation_type": "llm",
        "input": "turn-two-question",
        "output": output,
        "status": "OK",
        "status_message": None,
        "model": None,
        "provider": None,
        "start_time": None,
        "end_time": None,
        "latency_ms": 5,
        "cost": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "metadata": {},
        "tags": [],
        "parent_span_id": None,
        "span_attributes": {},
    }
    return SimpleNamespace(
        project_id=project.id, trace_id=full["trace"], resource_attrs={}, full=full
    )


class _FakeReader:
    def __init__(self, spans):
        self.spans = spans

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, span_id, project_ids=None):
        span = self.spans.get(span_id)
        if span is None or str(span.project_id) not in (project_ids or []):
            return None
        return span


@pytest.mark.django_db
@pytest.mark.parametrize("run_passes_workspace", [True, False])
def test_session_span_detail_reads_spans_in_the_run_workspace_only(
    organization, user, workspace, run_passes_workspace
):
    from accounts.models.workspace import Workspace
    from ai_tools.tools.web.trace_explorer import (
        TraceExplorerTool,
        clear_context_data,
        load_context_data,
    )
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        workspace_context,
    )
    from tracer.models.project import Project
    from tracer.services.trajectdb.span_reader import (
        TrajectDbSpanReader as CHSpanReader,
    )

    other_ws = Workspace.objects.create(
        name="Other team",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    project_fields = {"model_type": "GenerativeLLM", "trace_type": "observe"}
    run_project = Project.objects.create(
        name="Run project",
        organization=organization,
        workspace=workspace,
        **project_fields,
    )
    other_project = Project.objects.create(
        name="Other project",
        organization=organization,
        workspace=other_ws,
        **project_fields,
    )
    spans = {
        "span-two": _fake_span(run_project, "span-two", "turn-two-answer"),
        "span-other": _fake_span(other_project, "span-other", "other-team-answer"),
    }
    clear_workspace_context()

    config, _ = prepare_eval_config(
        eval_template=_agent_template(),
        config={},
        model="turing_large",
        organization_id=str(organization.id),
        # Without a run workspace the run takes the default one (the fixture's),
        # never the whole organization.
        workspace_id=str(workspace.id) if run_passes_workspace else None,
    )
    ctx = AgentEvaluator(**config, user_id=str(user.id))._build_tool_context()
    assert ctx.organization == organization
    assert ctx.workspace == workspace

    def span_detail(span_id):
        params = {
            "eval_id": "eval-1",
            "root": "session",
            "action": "span_detail",
            "query": span_id,
        }
        # Same binding as the agent loop's tool execution.
        with workspace_context(
            ctx.workspace, organization=ctx.organization, user=ctx.user
        ):
            return TraceExplorerTool().run(params, ctx)

    load_context_data("eval-1", "session", {"traces": []})
    try:
        with (
            patch(
                "tracer.services.trajectdb.span_reader.get_reader",
                return_value=_FakeReader(spans),
            ),
            patch.object(CHSpanReader, "to_django_dict", new=lambda span: span.full),
            patch(
                "ai_tools.tools.web.trace_explorer._explorer_trace_recording_gate",
                return_value=(
                    SimpleNamespace(payload=lambda full, attributes, key: full),
                    [None],
                ),
            ),
        ):
            same_session = span_detail("span-two")
            other_team = span_detail("span-other")
    finally:
        clear_context_data("eval-1")
        clear_workspace_context()

    assert not same_session.is_error, same_session.content
    assert "turn-two-answer" in same_session.content
    assert other_team.is_error
    assert "other-team-answer" not in other_team.content

"""Evaluation tools as a coding agent calls them, beside what the web app gets."""

import uuid
from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from agentic_eval.core_evals.fi_utils.sandbox import SandboxResponse
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import GeneratedTool, registry
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests._ch_seed import seed_ch_spans, truncate_ch_spans

pytestmark = pytest.mark.django_db

PLAYGROUND = "/model-hub/eval-playground/"
TEST_EVALUATION = "/model-hub/test-evaluation/"
SAVED_CODE = "def evaluate(output, **kwargs):\n    return False\n"
CALLERS_CODE = "def evaluate(output, **kwargs):\n    return True\n"

# The saved-evaluation run, wired here so that the tests do not depend on the
# name the catalog gives it.
RUN_SAVED = GeneratedTool(
    name="test_evaluation",
    description="Run a saved evaluation.",
    group="evaluations",
    input_schema={"type": "object"},
    annotations={"readOnlyHint": False},
    request={
        "method": "POST",
        "path": PLAYGROUND,
        "parameters": {
            "path": [],
            "query": [],
            "body": [
                "template_id",
                "mapping",
                "model",
                "params",
                "trace_id",
                "span_id",
            ],
        },
    },
    response={"unwrap": "result"},
    source={},
)
RUN_UNSAVED = GeneratedTool(
    name="test_unsaved_evaluation",
    description="Try a judge that is not saved.",
    group="evaluations",
    input_schema={"type": "object"},
    annotations={"readOnlyHint": False},
    request={
        "method": "POST",
        "path": TEST_EVALUATION,
        "parameters": {
            "path": [],
            "query": [],
            "body": [
                "name",
                "template_type",
                "model",
                "output_type",
                "criteria",
                "required_keys",
                "config",
            ],
        },
    },
    response={"unwrap": "result"},
    source={},
)


def saved_evaluation(name, *, organization=None, workspace=None, **fields):
    config = {
        "output": "Pass/Fail",
        "eval_type_id": "CustomPromptEvaluator",
        "required_keys": ["input", "output"],
        **fields.pop("config", {}),
    }
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=(OwnerChoices.USER.value if organization else OwnerChoices.SYSTEM.value),
        config=config,
        **{"eval_type": "llm", "visible_ui": True, **fields},
    )


@pytest.fixture
def sibling_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Sibling workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def agent(user, organization, workspace):
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )

    def call(tool, arguments):
        if isinstance(tool, str):
            tool = registry.get(tool)
        return executor.execute_sync(tool, arguments, context)

    return call


@pytest.fixture
def run_eval_func():
    with (
        mock.patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        mock.patch(
            "model_hub.views.separate_evals.run_eval_func",
            return_value={"output": "Passed", "reason": "Grounded."},
        ) as run,
    ):
        yield run


def unsaved_code(config, eval_type_id="CustomCodeEval"):
    return {
        "name": "try-my-code",
        "template_type": "Function",
        "eval_type_id": eval_type_id,
        "model": "",
        "output_type": "Pass/Fail",
        "required_keys": ["output"],
        "config": {"mapping": {"output": "hello"}, **config},
    }


# -- the unsaved definition ---------------------------------------------------


def test_unsaved_code_is_the_code_that_runs(
    auth_client, organization, sibling_workspace
):
    saved_evaluation(
        "somebody-elses-check",
        organization=organization,
        workspace=sibling_workspace,
        eval_type="code",
        config={"eval_type_id": "CustomCodeEval", "code": SAVED_CODE},
    )
    seen = []

    def execute(self, *args, **kwargs):
        seen.append(self.code)
        return SandboxResponse(
            {"status": "success", "data": True}, actual_language="python"
        )

    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        execute,
    ):
        response = auth_client.post(
            TEST_EVALUATION,
            unsaved_code({"config": {"code": CALLERS_CODE}}),
            format="json",
        )

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["output"] == "Passed"
    assert [code.strip() for code in seen] == [CALLERS_CODE.strip()]


def test_unsaved_code_evaluation_without_code_runs_nothing(
    auth_client, organization, sibling_workspace, run_eval_func
):
    saved_evaluation(
        "somebody-elses-check",
        organization=organization,
        workspace=sibling_workspace,
        eval_type="code",
        config={"eval_type_id": "CustomCodeEval", "code": SAVED_CODE},
    )

    response = auth_client.post(
        TEST_EVALUATION, unsaved_code({"config": {}}), format="json"
    )

    assert response.status_code == 400
    assert "template_id" in str(response.json())
    run_eval_func.assert_not_called()


def test_built_in_function_does_not_borrow_a_saved_evaluation(
    auth_client, organization, sibling_workspace, run_eval_func
):
    borrowed = saved_evaluation(
        "somebody-elses-contains",
        organization=organization,
        workspace=sibling_workspace,
        eval_type="code",
        config={"eval_type_id": "Contains", "required_keys": ["text"]},
    )

    response = auth_client.post(
        TEST_EVALUATION,
        unsaved_code({"config": {"keyword": "hello"}}, eval_type_id="Contains"),
        format="json",
    )

    assert response.status_code == 200, response.json()
    assert run_eval_func.call_args.args[2].id != borrowed.id


def unsaved_judge(template_type="Futureagi", model="turing_large", mapping=None):
    return {
        "name": "refund-test",
        "template_type": template_type,
        "model": model,
        "output_type": "Pass/Fail",
        "criteria": "Pass if {{output}} is polite.",
        "required_keys": ["output"],
        "config": {"mapping": mapping or {"output": "Thanks, happy to help!"}},
    }


@pytest.mark.parametrize(
    ("template_type", "model"), [("Futureagi", "turing_large"), ("Llm", "gpt-4o-mini")]
)
def test_unsaved_judge_is_the_judge_that_runs(
    auth_client, run_eval_func, template_type, model
):
    response = auth_client.post(
        TEST_EVALUATION, unsaved_judge(template_type, model), format="json"
    )

    assert response.status_code == 200, response.json()
    config, inputs = run_eval_func.call_args.args[:2]
    assert "Pass if {{output}} is polite." in str(config)
    assert inputs == {"output": "Thanks, happy to help!"}


def test_agent_run_of_an_unsaved_judge_without_its_input_is_not_billed(
    agent, auth_client, run_eval_func
):
    arguments = unsaved_judge(mapping={"answer": "Thanks!"})

    with pytest.raises(APIExecutionError, match="'output'.*config.mapping") as refused:
        agent(RUN_UNSAVED, arguments)

    assert refused.value.status_code == 400
    run_eval_func.assert_not_called()

    # Other callers keep the answer they always had.
    response = auth_client.post(TEST_EVALUATION, arguments, format="json")
    assert response.status_code == 200
    run_eval_func.assert_called_once()

    agent(RUN_UNSAVED, unsaved_judge())
    assert run_eval_func.call_count == 2


# -- the saved evaluation -----------------------------------------------------


def test_agent_run_uses_the_model_saved_with_the_evaluation(
    agent, auth_client, organization, workspace, run_eval_func
):
    template = saved_evaluation(
        "refund-judge",
        organization=organization,
        workspace=workspace,
        model="gpt-4o-mini",
    )
    arguments = {
        "template_id": str(template.id),
        "mapping": {"input": "Where is my refund?", "output": "Tomorrow."},
    }

    assert agent(RUN_SAVED, arguments)["output"] == "Passed"
    assert run_eval_func.call_args.kwargs["model"] == "gpt-4o-mini"

    agent(RUN_SAVED, {**arguments, "model": "turing_flash"})
    assert run_eval_func.call_args.kwargs["model"] == "turing_flash"

    # Other callers keep the default they always had.
    auth_client.post(PLAYGROUND, arguments, format="json")
    assert run_eval_func.call_args.kwargs["model"] == "turing_large"

    # Older rows hold a short name, which only this name map knows.
    template.model = "small"
    template.save(update_fields=["model"])
    agent(RUN_SAVED, arguments)
    assert run_eval_func.call_args.kwargs["model"] == "turing_small"


def test_agent_run_with_a_missing_input_is_not_billed(
    agent, auth_client, organization, workspace, run_eval_func
):
    template = saved_evaluation(
        "refund-judge",
        organization=organization,
        workspace=workspace,
        config={"custom_eval": True},
    )
    arguments = {
        "template_id": str(template.id),
        "mapping": {"input": "Where is my refund?", "answer": "Tomorrow."},
    }

    with pytest.raises(APIExecutionError) as refused:
        agent(RUN_SAVED, arguments)

    assert refused.value.status_code == 400
    assert "'output'" in str(refused.value)
    run_eval_func.assert_not_called()

    response = auth_client.post(PLAYGROUND, arguments, format="json")
    assert response.status_code == 200
    run_eval_func.assert_called_once()


def test_agent_run_with_an_unreadable_trace_is_not_billed(
    agent, organization, workspace, run_eval_func
):
    template = saved_evaluation(
        "refund-judge", organization=organization, workspace=workspace
    )

    with (
        mock.patch(
            "model_hub.views.separate_evals._playground_trace_context",
            return_value=None,
        ),
        pytest.raises(APIExecutionError) as refused,
    ):
        agent(
            RUN_SAVED,
            {
                "template_id": str(template.id),
                "mapping": {"input": "Where is my refund?", "output": "Tomorrow."},
                "trace_id": "7f3a9c2e-0000-4000-8000-000000000000",
            },
        )

    assert "trace_id" in str(refused.value)
    run_eval_func.assert_not_called()


NOT_FOR_LLM = "LLM evaluations cannot read the '"


@pytest.mark.parametrize("eval_type", ["agent", "llm"])
@pytest.mark.parametrize(
    ("instructions", "flags", "mapping", "reason"),
    [
        ("Pass if {{output}} is polite.", {"trace_context": True}, {}, "'output'"),
        (
            "Pass if {{output}} is polite.",
            {"trace_context": True},
            {"answer": "Tomorrow."},
            "'output'",
        ),
        ("Pass if {{trace}} is polite.", {}, {}, "Send trace_id"),
        ("Pass if {{session}} is polite.", {}, {}, "Send session_id"),
        ("Pass if {{span}} is polite.", {}, {}, "Send span_id"),
        ("Pass if {{call.transcript}} is polite.", {}, {}, "cannot supply"),
        ("Pass if {{row}} is polite.", {}, {}, "cannot supply"),
    ],
)
def test_agent_run_without_what_the_judge_reads_is_not_billed(
    agent, auth_client, run_eval_func, eval_type, instructions, flags, mapping, reason
):
    wanted = {
        "name": "polite-judge",
        "eval_type": eval_type,
        "instructions": instructions,
        "data_injection": flags,
    }
    if eval_type == "llm" and not reason.startswith("'"):
        # It would judge an empty text, so nobody can save one.
        with pytest.raises(APIExecutionError, match=NOT_FOR_LLM):
            agent("create_eval_template", wanted)
        return
    made = agent("create_eval_template", wanted)
    arguments = {"template_id": made["id"], "mapping": mapping}

    with pytest.raises(APIExecutionError, match=reason) as refused:
        agent(RUN_SAVED, arguments)

    assert refused.value.status_code == 400
    run_eval_func.assert_not_called()

    # Other callers keep the answer they always had.
    response = auth_client.post(PLAYGROUND, arguments, format="json")
    assert response.status_code == 200
    run_eval_func.assert_called_once()


@pytest.mark.parametrize(
    ("eval_type", "criteria", "messages", "reason"),
    [
        ("CustomPromptEvaluator", "Pass if {{span}} is polite.", [], NOT_FOR_LLM),
        ("CustomPromptEvaluator", "Pass if {{ trace.input }} is.", [], NOT_FOR_LLM),
        (
            "CustomPromptEvaluator",
            "Pass if it is polite.",
            [{"role": "user", "content": "Read {{span}}"}],
            NOT_FOR_LLM,
        ),
        ("AgentEvaluator", "Pass if {{row}} is polite.", [], "cannot supply"),
        ("AgentEvaluator", "Pass if {{call.transcript}} is.", [], "cannot supply"),
        ("AgentEvaluator", "Pass if {{span}} is polite.", [], None),
    ],
)
def test_a_span_id_does_not_stand_in_for_what_the_judge_cannot_read(
    agent, organization, workspace, run_eval_func, eval_type, criteria, messages, reason
):
    template = saved_evaluation(
        "polite-judge",
        organization=organization,
        workspace=workspace,
        criteria=criteria,
        config={
            "eval_type_id": eval_type,
            "required_keys": [],
            "rule_prompt": criteria,
            "messages": messages,
        },
    )
    project = Project.no_workspace_objects.create(
        name="bot",
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={},
        organization=organization,
        workspace=workspace,
    )
    trace = Trace.objects.create(project=project, name="chat")
    now = timezone.now()
    span = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name="answer",
        observation_type="llm",
        start_time=now - timedelta(seconds=2),
        end_time=now,
        input="Hello",
        output="Good day",
        status="OK",
    )
    arguments = {"template_id": str(template.id), "span_id": span.id}
    try:
        seed_ch_spans([span])
        if reason is None:
            agent(RUN_SAVED, arguments)
            run_eval_func.assert_called_once()
        else:
            with pytest.raises(APIExecutionError, match=reason) as refused:
                agent(RUN_SAVED, arguments)
            assert refused.value.status_code == 400
            run_eval_func.assert_not_called()
    finally:
        truncate_ch_spans()


def test_agent_run_reads_a_trace_of_its_own_workspace_only(
    agent, organization, workspace, sibling_workspace, run_eval_func
):
    template = saved_evaluation(
        "trace-judge",
        eval_type="agent",
        criteria="Pass if {{trace}} is polite.",
        config={"eval_type_id": "AgentEvaluator", "required_keys": []},
    )

    def trace_in(home):
        project = Project.no_workspace_objects.create(
            name=f"bot of {home.name}",
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
            organization=organization,
            workspace=home,
        )
        trace = Trace.objects.create(project=project, name="chat")
        now = timezone.now()
        span = ObservationSpan.objects.create(
            id=uuid.uuid4().hex[:16],
            project=project,
            trace=trace,
            name="chat",
            observation_type="llm",
            start_time=now - timedelta(seconds=2),
            end_time=now,
            input="Where is my refund?",
            output="Tomorrow.",
            status="OK",
        )
        seed_ch_spans([span])
        return str(trace.id), span.id

    arguments = {"template_id": str(template.id), "mapping": {}}
    try:
        own_trace, _ = trace_in(workspace)
        other_trace, other_span = trace_in(sibling_workspace)

        for other in ({"trace_id": other_trace}, {"span_id": other_span}):
            with pytest.raises(APIExecutionError, match="No data could be read"):
                agent(RUN_SAVED, {**arguments, **other})
        run_eval_func.assert_not_called()

        agent(RUN_SAVED, {**arguments, "trace_id": own_trace})
        assert run_eval_func.call_args.kwargs["trace_context"]["id"] == own_trace
    finally:
        truncate_ch_spans()


def test_agent_is_told_which_settings_a_built_in_check_has(
    agent, auth_client, run_eval_func
):
    template = saved_evaluation(
        "fuzzy_match",
        eval_type="code",
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output", "expected"],
            "config": {"case_insensitive": {"type": "boolean", "default": True}},
        },
    )
    arguments = {
        "template_id": str(template.id),
        "mapping": {"output": "Paris", "expected": "paris"},
        "params": {"ignore_case": False},
    }

    with pytest.raises(APIExecutionError) as refused:
        agent(RUN_SAVED, arguments)

    assert "no setting ignore_case. It has: case_insensitive" in str(refused.value)
    run_eval_func.assert_not_called()

    agent(RUN_SAVED, {**arguments, "params": {"case_insensitive": False}})
    assert run_eval_func.call_args.args[0]["params"] == {"case_insensitive": False}

    # Other callers keep the answer they always had.
    response = auth_client.post(PLAYGROUND, arguments, format="json")
    assert response.status_code == 200


def test_agent_is_told_what_a_composite_is_made_of(
    agent, organization, workspace, run_eval_func
):
    template = saved_evaluation(
        "support-quality",
        organization=organization,
        workspace=workspace,
        template_type="composite",
    )
    child = saved_evaluation(
        "tone-check", organization=organization, workspace=workspace
    )
    CompositeEvalChild.objects.create(parent=template, child=child)

    with pytest.raises(APIExecutionError) as refused:
        agent(RUN_SAVED, {"template_id": str(template.id), "mapping": {}})

    assert f"tone-check ({child.id})" in str(refused.value)
    run_eval_func.assert_not_called()


# -- making one ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("example", "required_keys"),
    [
        (
            {
                "instructions": "Fail if {{output}} promises a refund but {{input}} "
                "has no order number."
            },
            ["input", "output"],
        ),
        (
            {
                "eval_type": "code",
                "code": "def evaluate(output, **kwargs):\n    return len(output) < 500",
            },
            [],
        ),
        (
            {
                "instructions": "Grade {{output}}.",
                "output_type": "deterministic",
                "choice_scores": {"good": 1, "partly": 0.5, "bad": 0},
            },
            ["output"],
        ),
        (
            {
                "eval_type": "agent",
                "instructions": "Pass if {{output}} follows the policy.",
                "data_injection": {"trace_context": True},
            },
            ["output"],
        ),
    ],
)
def test_the_documented_examples_make_an_evaluation(agent, example, required_keys):
    made = agent("create_eval_template", {"name": "refund-needs-order-id", **example})
    saved = agent("get_eval_template", {"template_id": made["id"]})

    assert sorted(saved["required_keys"]) == required_keys

    agent("update_eval_template", {"template_id": made["id"], "description": "New."})
    changed = agent("get_eval_template", {"template_id": made["id"]})
    assert changed["description"] == "New."
    assert changed["instructions"] == saved["instructions"]
    assert changed["code"] == saved["code"]


# -- finding and reading ------------------------------------------------------


def test_agent_list_says_what_each_evaluation_checks_and_reads(agent, auth_client):
    saved_evaluation(
        "pii-check",
        description="Finds personal information in a reply.",
        config={"required_keys": ["output", "input"], "optional_keys": ["input"]},
    )
    query = {"search": "personal information", "owner_filter": "system"}

    [row] = agent("list_eval_templates", query)["items"]

    assert row["name"] == "pii-check"
    assert row["description"] == "Finds personal information in a reply."
    assert row["required_keys"] == ["output"]

    # The web app searches names only and gets the rows of the API contract.
    url = "/model-hub/eval-templates/list/"
    by_text = auth_client.post(url, query, format="json").json()["result"]
    assert by_text["items"] == []
    by_name = auth_client.post(
        url, {**query, "search": "pii check"}, format="json"
    ).json()["result"]
    assert "description" not in by_name["items"][0]


def test_agent_is_told_about_a_filter_that_does_not_exist(agent, auth_client):
    saved_evaluation("pii-check")

    with pytest.raises(APIExecutionError, match="Unknown filters: type.*eval_type"):
        agent("list_eval_templates", {"filters": {"type": ["code"]}})

    rows = agent("list_eval_templates", {"filters": {"eval_type": ["llm"]}})["items"]
    assert "pii-check" in {row["name"] for row in rows}

    # Other callers keep the answer they always had.
    response = auth_client.post(
        "/model-hub/eval-templates/list/",
        {"filters": {"type": ["code"]}},
        format="json",
    )
    assert response.status_code == 200


def test_agent_reads_the_judge_instructions_once(
    agent, auth_client, organization, workspace
):
    rubric = "Fail if {{output}} promises a refund."
    template = saved_evaluation(
        "refund-judge",
        organization=organization,
        workspace=workspace,
        criteria=rubric,
        config={"rule_prompt": rubric, "optional_keys": ["input"]},
    )

    answer = agent("get_eval_template", {"template_id": str(template.id)})

    assert answer["instructions"] == rubric
    assert "rule_prompt" not in answer["config"]
    assert answer["config"]["optional_keys"] == ["input"]

    web = auth_client.get(f"/model-hub/eval-templates/{template.id}/detail/").json()
    assert web["result"]["config"]["rule_prompt"] == rubric


def test_eval_group_name_is_the_callers_mistake(auth_client):
    response = auth_client.get("/model-hub/eval-groups/RAG/")

    assert response.status_code == 404
    assert "ID" in str(response.json())


def test_a_search_of_descriptions_does_not_answer_counts_of_names(agent, auth_client):
    saved_evaluation("pii-check", description="Finds a zebra in a reply.", config={})

    answer = agent("list_eval_templates", {"search": "zebra", "owner_filter": "system"})

    assert answer["total"] == 1
    assert "category_counts" not in answer

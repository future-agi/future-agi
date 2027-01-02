"""Online evaluation tools as a coding agent calls them."""

import json
from dataclasses import replace
from unittest import mock

import pytest

from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import GeneratedTool, registry
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus

pytestmark = pytest.mark.django_db

UPDATE_TASK = "/tracer/eval-task/update_eval_task/"
CONFIGS = "/tracer/custom-eval-config/"

# Wired here so that the test does not depend on the path in the catalog.
LIST_CONFIGS = GeneratedTool(
    name="list_eval_configs",
    description="List eval configs.",
    group="observability",
    input_schema={"type": "object"},
    annotations={"readOnlyHint": True},
    request={
        "method": "GET",
        "path": "/tracer/custom-eval-config/list_custom_eval_configs/",
        "parameters": {"path": [], "query": ["project_id", "task_id"], "body": []},
    },
    response={"unwrap": "result"},
    source={},
)


@pytest.fixture
def agent(user, organization, workspace):
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    return lambda tool, arguments: executor.execute_sync(
        registry.get(tool) if isinstance(tool, str) else tool, arguments, context
    )


@pytest.fixture
def start():
    with mock.patch("tracer.views.eval_task.start_eval_task_workflow_sync") as started:
        yield started


@pytest.fixture
def new_task(custom_eval_config):
    return {
        "project": str(custom_eval_config.project_id),
        "name": "prod-groundedness",
        "evals": [str(custom_eval_config.id)],
        "run_type": "continuous",
        "sampling_rate": 10,
    }


@pytest.mark.parametrize("status", ["paused", "completed"])
def test_a_status_sent_with_an_edit_starts_no_run_for_an_agent(
    agent, start, auth_client, eval_task, status, django_capture_on_commit_callbacks
):
    EvalTask.objects.filter(id=eval_task.id).update(status=EvalTaskStatus.COMPLETED)
    edit = {
        "eval_task_id": str(eval_task.id),
        "edit_type": "edit_rerun",
        "status": status,
    }

    # The tool does not offer the field, so it is sent past the tool's own check.
    tool = registry.get("update_eval_task")
    body = [*tool.request["parameters"]["body"], "status"]
    wider = replace(
        tool,
        input_schema={"type": "object"},
        request={**tool.request, "parameters": {"path": [], "query": [], "body": body}},
    )
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(APIExecutionError) as refused:
            agent(wider, edit)
    assert refused.value.status_code == 400
    assert "status cannot be changed here" in str(refused.value)
    eval_task.refresh_from_db()
    assert eval_task.status == EvalTaskStatus.COMPLETED
    start.assert_not_called()

    # Web, REST and SDK callers may send the whole task back; the edit is made.
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(UPDATE_TASK, edit, format="json")
    assert response.status_code == 200, response.content
    start.assert_called_once()


def test_second_config_of_one_name_is_answered_with_the_first(
    auth_client, custom_eval_config
):
    response = auth_client.post(
        CONFIGS,
        {
            "eval_template": str(custom_eval_config.eval_template_id),
            "project": str(custom_eval_config.project_id),
            "name": custom_eval_config.name,
            "mapping": {"output": "output.value"},
        },
        format="json",
    )

    assert response.status_code == 400
    message = str(response.json())
    assert str(custom_eval_config.id) in message
    assert "duplicate key" not in message
    assert CustomEvalConfig.objects.filter(name=custom_eval_config.name).count() == 1


def test_configs_without_a_name_are_not_taken_for_one_another(
    auth_client, custom_eval_config
):
    CustomEvalConfig.objects.filter(id=custom_eval_config.id).update(name=None)

    response = auth_client.post(
        CONFIGS,
        {
            "eval_template": str(custom_eval_config.eval_template_id),
            "project": str(custom_eval_config.project_id),
            "mapping": {"output": "output.value"},
        },
        format="json",
    )

    assert response.status_code == 200, response.json()


def test_own_code_is_attached_by_the_parameters_of_its_function(agent, project):
    made = agent(
        "create_eval_template",
        {
            "name": "short-reply",
            "eval_type": "code",
            "code": "def evaluate(output, **kwargs):\n    return len(output) < 500",
        },
    )

    config = agent(
        "create_eval_config",
        {
            "eval_template": made["id"],
            "project": str(project.id),
            "name": "short-reply-prod",
            "mapping": {"output": "output.value"},
        },
    )

    saved = CustomEvalConfig.objects.get(id=config["id"])
    assert saved.mapping == {"output": "output.value"}


def test_tone_needs_no_settings(auth_client, project):
    choices = ["joy", "anger"]
    tone = EvalTemplate.no_workspace_objects.create(
        name="tone",
        owner=OwnerChoices.SYSTEM.value,
        eval_type="agent",
        choices=choices,
        config={"required_keys": ["output"], "output": "choices"},
    )

    response = auth_client.post(
        CONFIGS,
        {
            "eval_template": str(tone.id),
            "project": str(project.id),
            "name": "tone-prod",
            "mapping": {"output": "output.value"},
        },
        format="json",
    )

    assert response.status_code == 200, response.json()
    saved = CustomEvalConfig.objects.get(id=response.json()["result"]["id"])
    assert saved.config["choices"] == choices


@pytest.mark.parametrize(
    "since", ["2026-12-01T00:00:00Z", "2026-12-01T00:00:00.000Z", "2026-12-01"]
)
def test_task_list_reads_any_iso_time(agent, eval_task, since):
    def listed(operator):
        condition = {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": operator,
                "filter_value": since,
            },
        }
        answer = agent("list_eval_tasks", {"filters": json.dumps([condition])})
        return [row["id"] for row in answer["table"]]

    eval_task.created_at = "2026-12-05T00:00:00Z"
    eval_task.save(update_fields=["created_at"])

    assert listed("greater_than") == [str(eval_task.id)]
    assert listed("less_than") == []


# -- the rules the tool descriptions state ------------------------------------


def test_a_task_with_every_documented_filter_starts_once(
    agent, start, new_task, django_capture_on_commit_callbacks
):
    condition = {
        "column_id": "customer.tier",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "gold",
        },
    }
    arguments = {
        **new_task,
        "filters": {"observation_type": ["llm"], "filters": [condition]},
        "weekly_spend_limit_usd": "25",
        "reuse_existing": True,
    }

    with django_capture_on_commit_callbacks(execute=True):
        first = agent("create_eval_task", arguments)
    with django_capture_on_commit_callbacks(execute=True):
        again = agent("create_eval_task", arguments)

    assert again["id"] == first["id"]
    assert again["matched_status"] == EvalTaskStatus.PENDING
    assert EvalTask.objects.filter(name="prod-groundedness").count() == 1
    start.assert_called_once()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"sampling_rate": 0.1}, "less than the minimum"),
        ({"run_type": "historical"}, "spans_limit is required"),
        ({"evals": "the template"}, "evals"),
        ({"project": "another project"}, "not found for project"),
    ],
)
def test_a_task_that_breaks_a_stated_rule_starts_nothing(
    agent, start, new_task, custom_eval_config, observe_project, change, reason
):
    if "evals" in change:
        change = {"evals": [str(custom_eval_config.eval_template_id)]}
    if "project" in change:
        change = {"project": str(observe_project.id)}

    with pytest.raises(APIExecutionError, match=reason) as refused:
        agent("create_eval_task", {**new_task, **change})

    assert refused.value.status_code == 400
    assert not EvalTask.objects.filter(name="prod-groundedness").exists()
    start.assert_not_called()


def test_changing_evals_and_rows_together_needs_a_fresh_run(
    agent, start, eval_task, custom_eval_config
):
    second = CustomEvalConfig.objects.create(
        project=custom_eval_config.project,
        eval_template=custom_eval_config.eval_template,
        name="second",
        mapping=custom_eval_config.mapping,
        config={},
    )
    EvalTask.objects.filter(id=eval_task.id).update(status=EvalTaskStatus.PAUSED)
    arguments = {
        "eval_task_id": str(eval_task.id),
        "evals": [str(second.id)],
        "sampling_rate": 50,
    }

    with pytest.raises(APIExecutionError, match="evaluations and rows together"):
        agent("update_eval_task", {**arguments, "edit_type": "edit_rerun"})
    assert list(eval_task.evals.values_list("id", flat=True)) != [second.id]

    agent("update_eval_task", {**arguments, "edit_type": "fresh_run"})
    assert list(eval_task.evals.values_list("id", flat=True)) == [second.id]


def test_configs_are_listed_for_one_project_or_one_task(
    agent, eval_task, custom_eval_config, observe_project
):
    elsewhere = CustomEvalConfig.objects.create(
        project=observe_project,
        eval_template=custom_eval_config.eval_template,
        name="elsewhere",
        mapping={"output": "output.value"},
        config={},
    )

    def listed(**arguments):
        return {row["id"] for row in agent(LIST_CONFIGS, arguments)}

    here = str(custom_eval_config.id)
    assert listed() == {here, str(elsewhere.id)}
    assert listed(project_id=str(observe_project.id)) == {str(elsewhere.id)}
    assert listed(task_id=str(eval_task.id)) == {here}


def test_resuming_a_task_moves_its_updated_at(agent, start, custom_eval_config):
    task = EvalTask.objects.create(
        project=custom_eval_config.project,
        name="prod-groundedness",
        filters={},
        sampling_rate=100,
        run_type="continuous",
        status=EvalTaskStatus.PAUSED,
    )
    before = task.updated_at

    agent("resume_eval_task", {"eval_task_id": str(task.id)})

    task.refresh_from_db()
    assert task.status == EvalTaskStatus.PENDING
    assert task.updated_at > before

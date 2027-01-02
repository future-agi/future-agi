"""Tools that pointed to an address the app no longer uses, run through the real API."""

import json
import uuid
from unittest.mock import patch

import pytest

from ai_tools.registry import registry
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate

pytestmark = pytest.mark.django_db


def test_a_knowledge_base_of_the_app_is_listed_and_read(tool_context):
    """Falcon said "there are no knowledge bases" beside a finished one."""
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Refund handbook",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        status=StatusType.COMPLETED.value,
    )
    listed = registry.get("list_knowledge_bases").run({"page_size": 50}, tool_context)
    assert not listed.is_error, listed.content
    [row] = listed.data["table_data"]
    assert (row["id"], row["name"]) == (str(kb.id), "Refund handbook")
    assert row["status"]
    assert listed.data["total_rows"] == 1

    files = registry.get("get_knowledge_base").run({"kb_id": str(kb.id)}, tool_context)
    assert not files.is_error, files.content


def saved_eval(context, **fields):
    return EvalTemplate.no_workspace_objects.create(
        **{
            "name": "polite-live",
            "organization": context.organization,
            "workspace": context.workspace,
            "owner": OwnerChoices.USER.value,
            "eval_type": "agent",
            "model": "gpt-4o-mini",
            "config": {"eval_type_id": "AgentEvaluator", "required_keys": ["output"]},
            **fields,
        }
    )


@pytest.fixture
def judge():
    with patch(
        "model_hub.views.separate_evals.run_eval_func",
        return_value={"output": "Passed", "reason": "It is polite."},
    ) as run:
        yield run


def run_saved(context, **arguments):
    return registry.get("run_evaluation").run(
        {"mapping": {"output": "Thank you."}, **arguments}, context
    )


@pytest.fixture
def test_address(auth_client):
    """The address of ``test_evaluation`` still takes a saved template by its ID."""

    def post(**arguments):
        return auth_client.post(
            "/model-hub/test-evaluation/",
            {"mapping": {"output": "Thank you."}, **arguments},
            format="json",
        )

    return post


@pytest.mark.parametrize("turing_denied", [True, False])
@pytest.mark.parametrize(
    ("fields", "asked", "used"),
    [
        ({}, {}, "gpt-4o-mini"),
        ({}, {"model": "gpt-4o"}, "gpt-4o"),
        ({"model": None}, {"in_config": True}, "gpt-4o-mini"),
    ],
    ids=["as-saved", "another-judge", "model-in-the-config"],
)
def test_a_saved_agent_eval_is_tested_with_its_own_template(
    tool_context, test_address, judge, fields, asked, used, turing_denied
):
    """0 of 24 tries ran: this address knew no agent evals. Then turing_large judged, and
    an installation without it refused an eval that has a model of its own."""
    asked = dict(asked)
    if asked.pop("in_config", False):
        config = {"eval_type_id": "AgentEvaluator", "required_keys": ["output"]}
        fields = {**fields, "config": {**config, "model": "gpt-4o-mini"}}
    template = saved_eval(tool_context, **fields)
    with patch("tfc.ee_gates._turing_denied_off_cloud", return_value=turing_denied):
        result = run_saved(tool_context, template_id=str(template.id), **asked)
        answer = test_address(
            template_id=str(template.id), template_type="single", **asked
        )
    assert not result.is_error, result.content
    assert "Passed" in result.content
    assert answer.status_code == 200, answer.data
    assert len(judge.call_args_list) == 2
    for call in judge.call_args_list:
        _, mapping, ran = call.args[:3]
        assert mapping == {"output": "Thank you."}
        assert ran.id == template.id
        assert call.kwargs["model"] == used


def test_a_composite_is_refused_with_the_reason(tool_context, test_address, judge):
    """ "Please retry" could never help."""
    both = saved_eval(tool_context, name="both", template_type="composite", config={})
    result = run_saved(tool_context, template_id=str(both.id))
    assert result.is_error
    assert "combines others and cannot be run here" in result.content
    answer = test_address(template_id=str(both.id))
    assert answer.status_code == 400
    assert "composite evaluation" in str(answer.data)
    assert "retry" not in (result.content + str(answer.data)).lower()
    judge.assert_not_called()


@pytest.mark.parametrize("config", [[], "x", {}, {"mapping": ["Hi"]}])
def test_a_wrong_config_is_answered(auth_client, tool_context, judge, config):
    template = saved_eval(tool_context)
    response = auth_client.post(
        "/model-hub/test-evaluation/",
        {"template_id": str(template.id), "config": config},
        format="json",
    )
    assert response.status_code == 400
    assert "output" in str(response.data)
    judge.assert_not_called()


@pytest.mark.parametrize("mapping", [{}, {"input": "Hi"}, {"Output": "Hi"}])
def test_a_missing_input_is_named_before_a_model_is_paid(
    tool_context, test_address, judge, mapping
):
    template = saved_eval(tool_context)
    result = run_saved(tool_context, template_id=str(template.id), mapping=mapping)
    assert result.is_error
    assert "missing required key: 'output'" in result.content
    assert "Nothing was run" in result.content
    answer = test_address(template_id=str(template.id), mapping=mapping)
    assert answer.status_code == 400
    assert "each input of this template: output" in str(answer.data)
    judge.assert_not_called()


CRITERIA = {
    "template_type": "Llm",
    "name": "polite",
    "criteria": "Is {{output}} polite?",
    "config": {"mapping": {"output": "Thank you."}},
    "output_type": "Pass/Fail",
    "required_keys": ["output"],
}


def test_the_arguments_of_before_still_work(tool_context, judge):
    """Clients and stored workflows test criteria that are not saved with them."""
    result = registry.get("test_evaluation").run(
        {**CRITERIA, "model": "gpt-4o-mini"}, tool_context
    )
    assert not result.is_error, result.content
    config, mapping, used = judge.call_args.args[:3]
    assert mapping == {"output": "Thank you."}
    assert used.criteria == "Is {{output}} polite?"
    assert judge.call_args.kwargs["eval_id"] == "CustomPromptEvaluator"
    assert judge.call_args.kwargs["model"] == "gpt-4o-mini"


def test_criteria_without_a_model_get_the_one_they_always_got(tool_context, judge):
    with patch("tfc.ee_gates._turing_denied_off_cloud", return_value=False):
        result = registry.get("test_evaluation").run(dict(CRITERIA), tool_context)
    assert not result.is_error, result.content
    assert judge.call_args.kwargs["model"] == "turing_large"


@pytest.mark.parametrize("left_out", ["config", "name", "output_type"])
def test_criteria_still_need_what_they_needed(auth_client, left_out):
    sent = {key: value for key, value in CRITERIA.items() if key != left_out}
    response = auth_client.post("/model-hub/test-evaluation/", sent, format="json")
    assert response.status_code == 400
    assert left_out in str(response.data) and "required" in str(response.data)


def test_a_model_sees_only_what_a_saved_eval_needs(tool_context):
    tool = registry.get("run_evaluation")
    assert set(tool.input_schema["required"]) == {"template_id", "mapping"}
    # A model that saw the criteria put the texts to judge into them.
    criteria = {"criteria", "config", "required_keys", "template_type", "output_type"}
    assert not criteria & set(tool.input_schema["properties"])
    assert "default" not in json.dumps(tool.input_schema["properties"]["model"])
    refused = tool.run({"template_id": str(uuid.uuid4()), "inputs": {}}, tool_context)
    assert refused.is_error and "inputs" in refused.content


def test_the_tool_waits_as_long_as_a_judge_may_take():
    """Given up after 30 seconds, the eval was paid for, and once more with each yes."""
    from ee.evals.llm.agent_evaluator.evaluator import AGENT_RUN_TIMEOUT_SECONDS

    for name in ("run_evaluation", "test_evaluation"):
        assert registry.get(name).timeout_seconds > AGENT_RUN_TIMEOUT_SECONDS
    assert registry.get("get_eval_template").timeout_seconds is None


def test_an_unknown_trace_is_not_found_and_not_to_be_tried_again(tool_context):
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2.query_builders.trace_detail import (
        TraceDetailHandlerV2,
    )

    with patch.object(TraceDetailHandlerV2, "fetch", side_effect=Trace.DoesNotExist):
        result = registry.get("get_trace").run({"id": str(uuid.uuid4())}, tool_context)
    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    said = json.dumps(result.content)
    assert "not found" in said and "try again" not in said.lower()

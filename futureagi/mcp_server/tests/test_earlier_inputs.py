"""Calls that were right in v1.68.3 still run, and the answer says what to change."""

from unittest.mock import Mock

import pytest
from asgiref.sync import sync_to_async

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.earlier_inputs import (
    earlier_inputs,
    earlier_inputs_notice,
    with_earlier_inputs,
    with_notice,
)
from mcp_server.generated_registry import registry
from mcp_server.tests.test_streamable_transport import (  # noqa: F401 - fixtures
    protocol_client,
)
from model_hub.models.develop_dataset import Dataset
from model_hub.models.run_prompt import PromptTemplate

UUID = "00000000-0000-4000-8000-000000000000"


@pytest.mark.parametrize("name", earlier_inputs())
def test_every_entry_is_a_tool_whose_inputs_changed(name):
    tool, earlier = registry.get(name), earlier_inputs()[name]
    before, now = earlier["inputSchema"], tool.input_schema
    gone = set(before["properties"]) - set(now["properties"])
    required = set(now.get("required", ())) - set(before.get("required", ()))
    narrowed = {
        field
        for field, schema in now["properties"].items()
        if "enum" in schema
        and schema["enum"] != before["properties"].get(field, {}).get("enum")
    }
    assert gone or required or narrowed
    assert set(earlier) <= {"inputSchema", "parameters", "response"}
    sent = {field for fields in earlier["parameters"].values() for field in fields}
    assert sent <= set(before["properties"])
    # The path is the one of today, so both must fill the same parts of it.
    path, path_now = earlier["parameters"]["path"], tool.request["parameters"]["path"]
    assert path == path_now


@pytest.mark.parametrize(
    ("name", "arguments", "change"),
    [
        ("list_dataset_evaluations", {"dataset_id": UUID}, "send eval_type"),
        (
            "list_projects",
            {"sort_by": "name", "sort_direction": "asc"},
            "leave out sort_by, sort_direction",
        ),
        (
            "list_trace_properties",
            {"workflow": "observability"},
            "leave out workflow and send cursor_mode, page_size, source",
        ),
        (
            "list_trace_properties",
            {"source": "users", "workflow": "observability"},
            "leave out workflow, send cursor_mode, page_size and change source to what "
            "the tool takes now",
        ),
        (
            "list_test_executions",
            {"status": ""},
            "change status to what the tool takes now",
        ),
    ],
)
def test_the_notice_names_what_to_change(name, arguments, change):
    tool = registry.get(name)
    assert not tool.validator.is_valid(arguments)
    assert with_earlier_inputs(tool, arguments) is not None
    assert earlier_inputs_notice(tool, arguments) == (
        f"This call fits the inputs that {name} had in v1.68.3. It was accepted, but "
        f"a later release will refuse it. To keep it working, {change}."
    )


def test_the_notice_says_that_a_prompt_did_not_run():
    notice = earlier_inputs_notice(registry.get("run_prompt"), {"id": UUID})
    assert "send is_run." in notice
    assert "nothing was run, only saved" in notice


def test_a_call_that_was_wrong_before_stays_wrong():
    projects = registry.get("list_projects")
    assert with_earlier_inputs(projects, {"sort_direction": "sideways"}) is None
    assert with_earlier_inputs(projects, {"never_an_input": 1}) is None
    assert with_earlier_inputs(registry.get("whoami"), {"never_an_input": 1}) is None


def test_the_notice_keeps_the_answer_and_its_other_notes():
    answer = {"items": [1], "_mcp": {"truncated": True}}
    assert with_notice(answer, "Change it.") == {
        "items": [1],
        "_mcp": {"truncated": True, "notice": "Change it."},
    }
    assert answer == {"items": [1], "_mcp": {"truncated": True}}
    for plain in ("Saved.", [1, 2], None):
        assert with_notice(plain, "Change it.") == {
            "result": plain,
            "_mcp": {"notice": "Change it."},
        }


def test_an_earlier_page_of_a_dataset_still_gives_the_next_cursor():
    tool = registry.get("get_dataset")
    before = with_earlier_inputs(tool, {"dataset_id": UUID, "exact_snapshot": True})
    assert "metadata.next_cursor" in tool.response["omit"]
    assert "metadata.next_cursor" not in before.response["omit"]
    assert before.response["unwrap"] == tool.response["unwrap"]


def test_the_in_app_agent_must_use_the_present_inputs():
    with pytest.raises(APIExecutionError, match="list_projects has no input sort_by"):
        DjangoAPIExecutor().execute_sync(
            registry.get("list_projects"),
            {"sort_by": "name"},
            MCPRequestContext(None, None, None),
        )


def test_a_failure_of_the_view_does_not_carry_the_arguments(monkeypatch):
    """A log of the failure prints the errors it came from, with their texts."""
    monkeypatch.setattr(
        DjangoAPIExecutor, "_render_path", Mock(side_effect=RuntimeError("view"))
    )
    with pytest.raises(RuntimeError, match="view") as error:
        DjangoAPIExecutor().execute_sync(
            registry.get("list_projects"),
            {"sort_by": "secret"},
            MCPRequestContext(None, None, None, api_key=object()),
        )
    assert error.value.__context__ is None


@pytest.mark.e2e
@pytest.mark.django_db(transaction=True)
async def test_an_earlier_input_still_reaches_the_api(
    protocol_client,  # noqa: F811
    organization,
    workspace,
):
    for name in ("refund agent", "greeting"):
        await sync_to_async(PromptTemplate.no_workspace_objects.create)(
            name=name, organization=organization, workspace=workspace
        )
    arguments = {"name": "refund"}
    async with protocol_client() as session:
        answers = [
            await session.call_tool("list_prompt_templates", arguments),
            await session.call_tool(
                "run_read_tool",
                {"name": "list_prompt_templates", "arguments": arguments},
            ),
        ]
        current = await session.call_tool("list_prompt_templates", {"search": "refund"})
    for answer in answers:
        assert not answer.isError, answer.content
        assert "refund agent" in answer.content[0].text
        assert "greeting" not in answer.content[0].text
        assert "leave out name." in answer.structuredContent["_mcp"]["notice"]
    assert "notice" not in (current.structuredContent.get("_mcp") or {})


@pytest.mark.e2e
@pytest.mark.django_db(transaction=True)
async def test_an_input_that_is_required_now_may_still_be_missing(
    protocol_client,  # noqa: F811
    workspace,
):
    async with protocol_client() as session:
        created = await session.call_tool(
            "create_dataset", {"new_dataset_name": "earlier inputs"}
        )
        assert not created.isError, created.content
        dataset = await sync_to_async(Dataset.no_workspace_objects.get)(
            name="earlier inputs", workspace=workspace
        )
        listing = await session.call_tool(
            "list_dataset_evaluations", {"dataset_id": str(dataset.id)}
        )
    assert not listing.isError, listing.content
    assert "send eval_type." in listing.structuredContent["_mcp"]["notice"]

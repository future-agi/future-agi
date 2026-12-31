"""An input that a tool no longer offers: what a client that still sends it is told.

The guides drop inputs that only the web app needs or that nobody used. The API still
knows them, so a call that sends one must be refused with its name, never answered as
if it had not been sent.
"""

from pathlib import Path

import pytest
import yaml
from asgiref.sync import sync_to_async

from mcp_server import mcp_app
from mcp_server.generated_registry import registry
from mcp_server.tests.test_streamable_transport import (  # noqa: F401 - fixtures
    protocol_client,
)
from model_hub.models.evals_metric import EvalTemplate

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]

CORE = [tool for tool in registry.list_all() if tool.tier == "core"]
DROPPED = {
    name: words.get("drop") or []
    for path in (Path(mcp_app.__file__).parent / "catalog/guide").glob("*.yaml")
    for name, words in yaml.safe_load(path.read_text()).items()
}
CASES = [(tool.name, field) for tool in CORE for field in DROPPED[tool.name]]
# A nested field is refused as well where its schema is closed; an open one passes it on.
TOP = [case for case in CASES if "." not in case[1]]
NESTED = {f"{name}.{field}" for name, field in CASES if "." in field}

UUID = "00000000-0000-4000-8000-000000000000"
BY_TYPE = {"integer": 1, "boolean": True, "array": [], "object": {}, "string": UUID}


def _required(tool):
    """The smallest arguments that pass, so that only the dropped input is wrong."""
    fields = tool.input_schema["properties"]
    return {
        name: fields[name].get("enum", [BY_TYPE.get(fields[name].get("type"), {})])[0]
        for name in tool.input_schema.get("required", ())
    }


async def _run(session, name, arguments):
    """The same call by name and through the runner that search_tools points to."""
    reads = registry.get(name).annotations["readOnlyHint"]
    runner = "run_read_tool" if reads else "run_write_tool"
    return [
        await session.call_tool(name, arguments),
        await session.call_tool(runner, {"name": name, "arguments": arguments}),
    ]


@pytest.mark.parametrize(("name", "field"), TOP, ids=[".".join(case) for case in TOP])
async def test_a_dropped_input_is_refused_by_name(
    protocol_client,  # noqa: F811
    monkeypatch,
    name,
    field,
):
    # Some core tools need a license, which the test installation has not.
    monkeypatch.setattr(
        "mcp_server.usage_helpers.check_ee_feature", lambda *_, **__: None
    )
    tool = registry.get(name)
    async with protocol_client() as session:
        for refused in await _run(session, name, {**_required(tool), field: "x"}):
            assert refused.isError
            error = refused.structuredContent["error"]
            assert error["code"] == "HTTP_400"
            assert error["message"] == (
                f"Invalid tool arguments: {name} has no input {field}. Leave it out. "
                f"The inputs are: {', '.join(tool.input_schema['properties'])}."
            )


def test_every_nested_drop_has_a_test_below():
    assert NESTED == {"add_dataset_rows.rows.order"} | {
        f"list_eval_templates.filters.{field}" for field in NESTED_FILTERS
    }


# Each of them, and which of the two evaluations below it finds.
NESTED_FILTERS = {
    "eval_type_not": (["code"], {"polite"}),
    "output_type_not": (["percentage"], {"polite"}),
    "template_type_not": (["composite"], {"polite", "exact"}),
    "tags_not": (["RAG"], {"exact"}),
    "created_by": (["System"], set()),
    "created_by_not": (["System"], {"polite", "exact"}),
    "names": (["exact"], {"exact"}),
    "names_not": (["exact"], {"polite"}),
}


@pytest.mark.parametrize("field", NESTED_FILTERS)
async def test_a_nested_filter_that_left_the_schema_still_filters(
    protocol_client,  # noqa: F811
    organization,
    workspace,
    field,
):
    values, found = NESTED_FILTERS[field]
    for name, kind, output, tags in (
        ("polite", "llm", "Pass/Fail", ["RAG"]),
        ("exact", "code", "score", ["text"]),
    ):
        await sync_to_async(EvalTemplate.no_workspace_objects.create)(
            name=name,
            owner="user",
            eval_type=kind,
            eval_tags=tags,
            config={"output": output},
            organization=organization,
            workspace=workspace,
        )
    async with protocol_client() as session:
        for answer in await _run(
            session,
            "list_eval_templates",
            {"owner_filter": "user", "filters": {field: values}},
        ):
            assert not answer.isError, answer.content
            rows = answer.structuredContent["items"]
            assert {row["name"] for row in rows} == found


async def test_the_dropped_order_of_a_row_is_refused_by_name(protocol_client):  # noqa: F811
    async with protocol_client() as session:
        rows = [{"order": 7, "cells": [{"column_name": "q", "value": "Hi"}]}]
        for refused in await _run(
            session, "add_dataset_rows", {"dataset_id": UUID, "rows": rows}
        ):
            assert refused.isError
            assert refused.structuredContent["error"]["message"] == (
                "Invalid tool arguments: add_dataset_rows.rows.0 has no input order. "
                "Leave it out. The inputs are: id, cells."
            )

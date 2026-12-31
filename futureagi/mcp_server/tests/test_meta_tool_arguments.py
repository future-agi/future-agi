"""tools/call with arguments of the wrong type, as some clients send them."""

import json

import pytest

from mcp_server.tests.test_streamable_transport import (  # noqa: F401 - fixture
    protocol_client,
)

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize(
    "tool", ["search_tools", "run_read_tool", "run_write_tool", "list_projects"]
)
@pytest.mark.parametrize("arguments", [None, [], "list my datasets"])
async def test_arguments_of_a_wrong_type_get_a_structured_answer(
    protocol_client,  # noqa: F811
    tool,
    arguments,
):
    async with protocol_client(with_http=True) as (session, http):
        response = await http.post(
            "http://localhost/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
        )
        assert response.status_code in (200, 400), response.text
        body = response.text
        if "data: " in body:
            body = body.split("data: ", 1)[1]
        answer = json.loads(body)
        assert answer["id"] == 7
        if "error" in answer:
            assert answer["error"]["message"]
        elif tool == "list_projects" and arguments is None:
            # Null means no arguments, and this tool needs none.
            assert not answer["result"]["isError"]
            assert "projects" in answer["result"]["structuredContent"]
        else:
            assert answer["result"]["isError"]
            error = answer["result"]["structuredContent"]["error"]
            assert error["code"] == "HTTP_400" and error["message"]
        # The server still answers.
        assert (await session.list_tools()).tools

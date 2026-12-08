import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from rest_framework.response import Response

from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from tracer.serializers.observation_span import SpanObserveListQuerySerializer
from tracer.serializers.trace import TraceObserveListQuerySerializer
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("use_default_workspace", [False, True])
async def test_executor_calls_existing_django_api(
    user, workspace, use_default_workspace
):
    context = MCPRequestContext(
        user=user,
        organization=user.organization,
        workspace=None if use_default_workspace else workspace,
    )

    result = await executor.execute(registry.get("whoami"), {}, context)

    assert str(result["id"]) == str(user.id)


def test_executor_renders_and_quotes_path_parameters():
    assert (
        executor._render_path("/things/{id}/", ["id"], {"id": "a/b"})
        == "/things/a%2Fb/"
    )


def test_executor_rejects_missing_path_parameter():
    with pytest.raises(APIExecutionError, match="Missing required path parameter"):
        executor._render_path("/things/{id}/", ["id"], {})


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_executor_returns_api_not_found_as_tool_error(user, workspace):
    context = MCPRequestContext(
        user=user,
        organization=user.organization,
        workspace=workspace,
    )

    with pytest.raises(APIExecutionError) as exc_info:
        await executor.execute(
            registry.get("get_prompt_template"), {"id": str(uuid.uuid4())}, context
        )

    # Preserve the endpoint's existing status contract rather than translating
    # errors in the MCP layer.
    assert exc_info.value.status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tool_name,serializer_class,query_mode",
    [
        ("search_traces", TraceObserveListQuerySerializer, "trace"),
        ("list_spans", SpanObserveListQuerySerializer, "span"),
    ],
)
@pytest.mark.parametrize(
    "key,filter_type,filter_op,filter_value,predicate,bound_value",
    [
        ("metadata.retry_count", "number", "greater_than", 3, "attrs_number", 3.0),
        ("metadata.vip", "boolean", "equals", True, "attrs_bool", 1),
    ],
)
def test_executor_passes_typed_metadata_span_attribute_filters_unchanged(
    user,
    workspace,
    tool_name,
    serializer_class,
    query_mode,
    key,
    filter_type,
    filter_op,
    filter_value,
    predicate,
    bound_value,
):
    """TH-11542: derived metadata.<key> scalars filter through MCP list tools."""
    filters = [
        {
            "column_id": key,
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": filter_type,
                "filter_op": filter_op,
                "filter_value": filter_value,
            },
        }
    ]
    raw = json.dumps(filters)
    view = Mock(return_value=Response({"result": {"ok": True}}))
    match = SimpleNamespace(func=view, args=(), kwargs={})
    with patch("mcp_server.api_executor.resolve", return_value=match):
        executor.execute_sync(
            registry.get(tool_name),
            {"filters": raw},
            MCPRequestContext(user, user.organization, workspace),
        )

    sent = view.call_args.args[0].GET["filters"]
    assert sent == raw
    serializer = serializer_class(data={"filters": sent})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["filters"] == filters

    # Both list routes compile filters with the CH25 builder (attrs_* maps).
    where, params = ClickHouseFilterBuilderV2(
        table="spans", query_mode=query_mode
    ).translate(serializer.validated_data["filters"])
    comparison = ">" if filter_op == "greater_than" else "="
    assert f"{predicate}[%(attr_key_1)s] {comparison} %(attr_2)s" in where
    assert params["attr_key_1"] == key
    assert params["attr_2"] == bound_value
    assert type(params["attr_2"]) is type(bound_value)

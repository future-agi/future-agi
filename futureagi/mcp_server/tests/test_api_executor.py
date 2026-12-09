import asyncio
import json
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch, sentinel

import pytest
from asgiref.sync import ThreadSensitiveContext
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from accounts.models.organization_membership import OrganizationMembership
from accounts.tests._api_key_tenant import user_key_tenant
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
)
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401
from tracer.serializers.observation_span import SpanObserveListQuerySerializer
from tracer.serializers.trace import TraceObserveListQuerySerializer
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_executor_calls_existing_django_api(user, workspace):
    context = MCPRequestContext(
        user=user,
        organization=user.organization,
        workspace=workspace,
    )

    result = await executor.execute(registry.get("whoami"), {}, context)

    assert str(result["id"]) == str(user.id)


@pytest.mark.django_db(transaction=True)
def test_key_executor_rechecks_membership_on_configured_database(
    lagging_replica,  # noqa: F811
    settings,
):
    key, user = user_key_tenant(key_type="mcp", active=True)
    context = MCPRequestContext(user, key.organization, key.workspace, api_key=key)
    tool = registry.get("whoami")
    settings.READ_REPLICA_OPT_IN = ["OrganizationMembership"]
    lagging_replica.freeze()
    view = Mock(return_value=Response({"result": {"ok": True}}))
    match = SimpleNamespace(func=view, args=(), kwargs={})
    with patch("mcp_server.api_executor.resolve", return_value=match):
        with (
            lagging_replica.capture() as replica_reads,
            CaptureQueriesContext(connection) as primary_reads,
        ):
            assert executor.execute_sync(tool, {}, context) == {"ok": True}

        table = OrganizationMembership._meta.db_table
        assert any(table in query["sql"] for query in replica_reads)
        assert not any(table in query["sql"] for query in primary_reads)

        lagging_replica.thaw()
        OrganizationMembership.all_objects.using("default").filter(
            user=user, organization=key.organization
        ).delete()
        with pytest.raises(
            APIExecutionError, match="Access denied to this organization"
        ) as exc:
            executor.execute_sync(tool, {}, context)

    assert exc.value.status_code == 403
    view.assert_called_once()
    request = view.call_args.args[0]
    assert request.organization == key.organization
    assert request.workspace == key.workspace


def current_context():
    return get_current_workspace(), get_current_organization(), get_current_user()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_execute_restores_cancelled_caller_context(monkeypatch, user, workspace):
    context = MCPRequestContext(user, user.organization, workspace)
    loop = asyncio.get_running_loop()
    release = threading.Event()
    released = []

    def view(request):
        assert current_context() == (workspace, context.organization, user)
        loop.call_soon_threadsafe(task.cancel)
        released.append(release.wait(timeout=10))
        return Response({"result": {"ok": True}})

    async def call():
        set_workspace_context(workspace=None, organization=None, user=sentinel.caller)
        caller = current_context()
        try:
            await executor.execute(registry.get("whoami"), {}, context)
        finally:
            assert current_context() == caller

    match = SimpleNamespace(func=view, args=(), kwargs={})
    monkeypatch.setattr("mcp_server.api_executor.resolve", lambda path: match)
    # Join the worker after releasing it, before the database fixtures tear down.
    async with ThreadSensitiveContext():
        task = asyncio.create_task(call())
        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        finally:
            release.set()
    assert released == [True]


@pytest.mark.django_db
@pytest.mark.parametrize("exit_path", ["return", "before_view", "in_view"])
def test_execute_sync_restores_caller_context(monkeypatch, user, workspace, exit_path):
    context = MCPRequestContext(user, user.organization, workspace)
    observed = []

    def view(request):
        observed.append(current_context())
        if exit_path == "in_view":
            raise RuntimeError("view unavailable")
        return Response({"result": {"ok": True}})

    def refuse(request, context):
        observed.append(current_context())
        raise PermissionDenied("workspace unavailable")

    match = SimpleNamespace(func=view, args=(), kwargs={})
    monkeypatch.setattr("mcp_server.api_executor.resolve", lambda path: match)
    set_workspace_context(workspace=None, organization=context.organization, user=None)
    caller = current_context()
    tool = registry.get("whoami")
    if exit_path == "before_view":
        monkeypatch.setattr(executor, "_require_authenticated_tenant", refuse)
        with pytest.raises(APIExecutionError, match="workspace unavailable"):
            executor.execute_sync(tool, {}, context)
    elif exit_path == "in_view":
        with pytest.raises(RuntimeError, match="view unavailable"):
            executor.execute_sync(tool, {}, context)
    else:
        executor.execute_sync(tool, {}, context)

    assert observed == [(workspace, context.organization, user)]
    assert current_context() == caller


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

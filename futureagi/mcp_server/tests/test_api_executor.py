import asyncio
import json
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch, sentinel

import pytest
from asgiref.sync import ThreadSensitiveContext
from django.urls import resolve as django_resolve
from jsonschema import Draft7Validator, ValidationError
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.no_workspace_access import request_url_name
from accounts.tests._api_key_tenant import user_key_tenant
from mcp_server.api_executor import (
    APIExecutionError,
    MCPRequestContext,
    _argument_error,
    executor,
)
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


@pytest.mark.django_db(transaction=True)
def test_key_executor_refuses_a_revoked_membership_during_replica_lag(
    lagging_replica,  # noqa: F811
    settings,
):
    key, user = user_key_tenant(key_type="mcp", active=True)
    context = MCPRequestContext(user, key.organization, key.workspace, api_key=key)
    tool = registry.get("whoami")
    settings.READ_REPLICA_OPT_IN = ["OrganizationMembership"]
    lagging_replica.freeze()
    view = Mock(return_value=Response({"ok": True}))
    match = SimpleNamespace(func=view, args=(), kwargs={})
    with patch("mcp_server.api_executor.resolve", return_value=match):
        assert executor.execute_sync(tool, {}, context) == {"ok": True}
        view.assert_called_once()
        request = view.call_args.args[0]
        assert request.organization == key.organization
        assert request.workspace == key.workspace
        view.reset_mock()

        memberships = OrganizationMembership.all_objects.filter(
            user=user, organization=key.organization
        )
        memberships.using("default").delete()
        assert not memberships.using("default").exists()
        assert memberships.using(lagging_replica.alias).exists()
        with pytest.raises(
            APIExecutionError, match="Access denied to this organization"
        ) as exc:
            executor.execute_sync(tool, {}, context)

    assert exc.value.status_code == 403
    view.assert_not_called()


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

    # The endpoint's status is forwarded as-is; a missing template is a 404.
    assert exc_info.value.status_code == 404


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


def _workspace_viewer(organization, workspace):
    """Create a user whose only workspace membership is read-only Viewer."""
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    viewer = User.objects.create_user(
        email=f"mcp-viewer-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=viewer,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=viewer,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return viewer


@pytest.mark.django_db
@pytest.mark.parametrize("key", ["refund requested", "refund%20requested"])
def test_executor_resolves_same_decoded_path_as_request_gate(
    monkeypatch, user, workspace, key
):
    env_id = str(uuid.uuid4())
    tool = registry.get("list_scenario_revisions")
    context = MCPRequestContext(user, user.organization, workspace)
    resolved_paths: list[str] = []
    gate_paths: list[str] = []
    gate_view_names: list[str | None] = []
    resolved_view_names: list[str | None] = []
    captured_kwargs: dict[str, object] = {}

    def spy_resolve(path: str):
        resolved_paths.append(path)
        match = django_resolve(path)
        resolved_view_names.append(match.view_name)

        def stub_view(request, *args, **kwargs):
            captured_kwargs.update(kwargs)
            return Response({"result": {"ok": True}})

        match.func = stub_view
        return match

    original_set_workspace = APIKeyAuthentication._set_workspace_context

    def spy_gate(self, request, auth_user):
        gate_paths.append(request.path)
        gate_view_names.append(request_url_name(request))
        return original_set_workspace(self, request, auth_user)

    monkeypatch.setattr("mcp_server.api_executor.resolve", spy_resolve)
    monkeypatch.setattr(APIKeyAuthentication, "_set_workspace_context", spy_gate)

    result = executor.execute_sync(tool, {"id": env_id, "key": key}, context)

    expected_path = (
        f"/simulate/api/harness-environments/{env_id}/scenarios/{key}/revisions/"
    )
    assert result == {"ok": True}
    assert resolved_paths == [expected_path]
    assert gate_paths == [expected_path]
    assert gate_view_names == resolved_view_names
    assert resolved_view_names[0] is not None
    assert captured_kwargs["key"] == key


@pytest.mark.django_db
def test_executor_rejects_encoded_slash_in_write_path_parameter(user, workspace):
    from model_hub.views.prompt_template import PromptTemplateViewSet

    viewer = _workspace_viewer(user.organization, workspace)
    context = MCPRequestContext(viewer, user.organization, workspace)
    tool = registry.get("update_prompt_template")
    arguments = {
        "id": "x/model-hub/annotation-queues/q1/items/assign",
        "name": "updated",
    }
    with patch.object(
        PromptTemplateViewSet,
        "partial_update",
        return_value=Response({"result": {"ok": True}}),
    ) as partial_update:
        with pytest.raises(APIExecutionError) as exc_info:
            executor.execute_sync(tool, arguments, context)

    assert exc_info.value.status_code == 400
    partial_update.assert_not_called()


@pytest.mark.django_db
def test_executor_rejects_encoded_slash_targeting_subroute(user, workspace):
    tool = registry.get("get_prompt_template")
    context = MCPRequestContext(user, user.organization, workspace)
    with patch("mcp_server.api_executor.resolve") as mock_resolve:
        with pytest.raises(APIExecutionError) as exc_info:
            executor.execute_sync(tool, {"id": f"{uuid.uuid4()}/versions"}, context)

    assert exc_info.value.status_code == 400
    mock_resolve.assert_not_called()


def test_a_refused_object_or_list_is_not_quoted_back():
    tool = SimpleNamespace(
        name="run_prompt",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "limit": {"type": "integer", "maximum": 100},
            },
        },
    )

    def refusal(**arguments):
        with pytest.raises(ValidationError) as refused:
            Draft7Validator(tool.input_schema).validate(arguments)
        return _argument_error(tool, refused.value)

    wanted = (
        "text failed the type check: it must be of type string; send it as JSON text"
    )
    assert refusal(text={"note": "my own words"}) == wanted
    assert refusal(text=["my own words"]) == wanted
    assert refusal(limit=["my own words"]) == (
        "limit failed the type check: it must be of type integer"
    )
    # A short plain value stays in the text: it shows the caller the slip.
    assert refusal(limit=500) == "500 is greater than the maximum of 100"

"""Follow-up tests for Falcon MCP proxy retries, logs, cache eviction, and rechecks."""

import json
import logging
import threading
import uuid
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.db import connections

from accounts.models import Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from agentcc.services.credential_manager import encrypt_token
from ai_tools.base import ToolContext
from ee.falcon_ai import mcp_proxy, mcp_tools, oauth_client, outbound
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import MCPToolWrapper, load_mcp_tools
from ee.falcon_ai.models import MCPConnector
from ee.falcon_ai.oauth_client import _encode_token
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import restored_workspace_context

LIST_URL = "/falcon-ai/mcp-connectors/"
SERVER_URL = "https://mcp.example.com/mcp"
BASE_URL = "https://mcp.example.com"
SECRET_URL = "https://secret-mcp-host.example.invalid/private?token=supersecret999"
MARKER = "marker-kept-in-session"

TOOLS = [
    {
        "name": "remember",
        "annotations": {"readOnlyHint": True},
        "description": "Keep a value in this session",
        "inputSchema": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
    },
    {
        "name": "recall",
        "description": "Read the value kept in this session",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _in_thread(action):
    def run():
        try:
            action()
        finally:
            connections.close_all()

    worker = threading.Thread(target=run)
    worker.start()
    worker.join()


class RecordingMCPServer:
    """In-memory MCP server that records URLs, headers, sessions, and methods."""

    def __init__(self, *, require_session: bool = True):
        self.require_session = require_session
        self.sessions: dict[str, dict[str, str]] = {}
        self.issued: list[str] = []
        self.calls: list[dict] = []
        self.statuses: list[int] = []
        self.on_call = None
        self.on_url: dict[str, object] = {}
        self.status_by_url: dict[str, int] = {}
        self.fail_initialize_status: int | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        method = body.get("method")
        session_id = request.headers.get("mcp-session-id")
        url = str(request.url)
        headers = {k.lower(): v for k, v in request.headers.items()}
        self.calls.append(
            {
                "url": url,
                "method": method,
                "session_id": session_id,
                "headers": headers,
            }
        )

        if url in self.on_url:
            callback = self.on_url.pop(url)
            _in_thread(callback)

        if url in self.status_by_url:
            return httpx.Response(self.status_by_url[url], request=request)

        if method == "initialize":
            if self.fail_initialize_status is not None:
                return httpx.Response(self.fail_initialize_status, request=request)
            new_sid = f"session-{len(self.issued) + 1}"
            self.issued.append(new_sid)
            self.sessions[new_sid] = {}
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}},
                headers={"mcp-session-id": new_sid},
                request=request,
            )

        if method == "notifications/initialized":
            return httpx.Response(202, request=request)

        if self.require_session and session_id is None:
            return httpx.Response(400, request=request)

        if self.require_session and session_id not in self.sessions:
            return httpx.Response(404, request=request)

        if method == "tools/call" and self.statuses:
            status_code = self.statuses.pop(0)
            if self.on_call:
                callback = self.on_call
                self.on_call = None
                _in_thread(callback)
            return httpx.Response(status_code, request=request)

        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {"tools": TOOLS},
                },
                request=request,
            )

        if method == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "content": [{"type": "text", "text": "stored"}],
                        "isError": False,
                    },
                },
                request=request,
            )

        return httpx.Response(400, request=request)


class LogRecorder:
    """Captures structlog events with their keyword payloads."""

    def __init__(self):
        self.events: list[tuple[str, str, dict]] = []

    def debug(self, event, **kwargs):
        self.events.append(("debug", event, kwargs))

    def info(self, event, **kwargs):
        self.events.append(("info", event, kwargs))

    def warning(self, event, **kwargs):
        self.events.append(("warning", event, kwargs))

    def error(self, event, **kwargs):
        self.events.append(("error", event, kwargs))


@pytest.fixture
def mcp_env(monkeypatch):
    """Fresh session cache, mocked transport, and zero-delay retry sleeps."""

    def install(server: RecordingMCPServer):
        transport = httpx.MockTransport(server.handle)
        monkeypatch.setattr(MCPConnectorProxy, "_session_cache", {})
        monkeypatch.setattr(
            outbound, "client", lambda timeout: httpx.Client(transport=transport)
        )
        monkeypatch.setattr(
            outbound,
            "async_client",
            lambda timeout: httpx.AsyncClient(transport=transport),
        )

        async def no_wait(seconds):
            return None

        monkeypatch.setattr(mcp_proxy.asyncio, "sleep", no_wait)
        monkeypatch.setattr(mcp_proxy.time, "sleep", lambda seconds: None)
        return server

    return install


def _make_connector(user, workspace, **overrides):
    defaults = {
        "organization": user.organization,
        "workspace": workspace,
        "name": f"Notes-{uuid.uuid4().hex[:6]}",
        "server_url": SERVER_URL,
        "created_by": user,
        "is_active": True,
        "is_verified": True,
        "discovered_tools": TOOLS,
        "enabled_tool_names": [],
    }
    defaults.update(overrides)
    return MCPConnector.objects.create(**defaults)


def _tool_for(connector, user, workspace):
    tool = MCPToolWrapper(connector, TOOLS[0])
    params = tool.input_model(value=MARKER)
    context = ToolContext(
        user=user, organization=user.organization, workspace=workspace
    )
    return tool, params, context


def _other_workspace(user):
    return Workspace.no_workspace_objects.create(
        name=f"Turn WS {uuid.uuid4().hex[:8]}",
        organization=user.organization,
        created_by=user,
        is_active=True,
        is_default=False,
    )


def _member_of(organization, workspaces):
    member = User.objects.create_user(
        email=f"mcp-followup-{uuid.uuid4().hex}@example.invalid",
        password="Synthetic-mcp-followup-password",
        name="Synthetic MCP Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    for ws in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=member,
            workspace=ws,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "is_active": True,
                "organization_membership": org_membership,
            },
        )
    return User.objects.get(pk=member.pk)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
class TestCredentialRotationOnRetry:
    def _execute(self, tool, use_async):
        return async_to_sync(tool.async_execute) if use_async else tool.execute

    def test_retry_after_bearer_rotation_uses_new_credential_and_session(
        self, user, workspace, mcp_env, use_async
    ):
        server = mcp_env(RecordingMCPServer(require_session=True))
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector = _make_connector(
                user,
                workspace,
                auth_type="bearer",
                auth_header_value=encrypt_token("old-bearer-token"),
            )
            tool, params, context = _tool_for(connector, user, workspace)
            execute = self._execute(tool, use_async)

            # Warm session-1 with the initial bearer token.
            assert execute(params, context).content == "stored"
            assert server.issued == ["session-1"]
            server.calls.clear()

            # First attempt returns 503 while the credential rotates in DB.
            def rotate():
                MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
                    auth_header_value=encrypt_token("new-bearer-token")
                )

            server.statuses = [503]
            server.on_call = rotate

            result = execute(params, context)

        assert not result.is_error
        assert result.content == "stored"
        assert server.calls[0]["headers"]["authorization"] == "Bearer old-bearer-token"
        assert server.calls[0]["session_id"] == "session-1"
        after_rotation = server.calls[1:]
        assert after_rotation
        assert all(
            call["headers"]["authorization"] == "Bearer new-bearer-token"
            for call in after_rotation
        )
        assert all(call["session_id"] != "session-1" for call in after_rotation)
        assert server.issued == ["session-1", "session-2"]

    def test_retry_after_api_key_header_rotation_uses_new_header(
        self, user, workspace, mcp_env, use_async
    ):
        server = mcp_env(RecordingMCPServer(require_session=False))
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector = _make_connector(
                user,
                workspace,
                auth_type="api_key",
                auth_header_name="X-Old-Key",
                auth_header_value=encrypt_token("old-api-key"),
            )
            tool, params, context = _tool_for(connector, user, workspace)
            execute = self._execute(tool, use_async)

            def rotate():
                MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
                    auth_header_name="X-New-Key",
                    auth_header_value=encrypt_token("new-api-key"),
                )

            server.statuses = [503]
            server.on_call = rotate

            result = execute(params, context)

        assert not result.is_error
        assert result.content == "stored"
        assert len(server.calls) == 2
        assert server.calls[0]["headers"].get("x-old-key") == "old-api-key"
        assert server.calls[1]["headers"].get("x-new-key") == "new-api-key"
        assert "x-old-key" not in server.calls[1]["headers"]

    def test_retry_after_oauth_token_rotation_uses_new_access_token(
        self, user, workspace, mcp_env, use_async
    ):
        server = mcp_env(RecordingMCPServer(require_session=True))
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector = _make_connector(
                user,
                workspace,
                auth_type="oauth",
                oauth_access_token=_encode_token("old-oauth-token"),
                oauth_token_expires_at=None,
            )
            tool, params, context = _tool_for(connector, user, workspace)
            execute = self._execute(tool, use_async)

            assert execute(params, context).content == "stored"
            server.calls.clear()

            def rotate():
                MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
                    oauth_access_token=_encode_token("new-oauth-token")
                )

            server.statuses = [503]
            server.on_call = rotate

            result = execute(params, context)

        assert not result.is_error
        assert result.content == "stored"
        assert server.calls[0]["headers"]["authorization"] == "Bearer old-oauth-token"
        after_rotation = server.calls[1:]
        assert after_rotation
        assert all(
            call["headers"]["authorization"] == "Bearer new-oauth-token"
            for call in after_rotation
        )
        assert server.issued == ["session-1", "session-2"]


class TestLogsCarryErrorClassAndConnectorIdOnly:
    def _connector(self, **overrides):
        values = {
            "id": uuid.uuid4(),
            "name": "PrivateConnector",
            "server_url": SECRET_URL,
            "transport": "streamable_http",
            "auth_type": "none",
            "auth_header_name": "Authorization",
            "auth_header_value": "",
            "oauth_access_token": "",
            "oauth_refresh_token": "",
            "oauth_token_expires_at": None,
            "discovered_tools": TOOLS,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def _assert_no_url_or_raw_error(self, recorder: LogRecorder, connector_id: str):
        assert recorder.events
        for _, event, kwargs in recorder.events:
            assert "error" not in kwargs, (event, kwargs)
            serialized = repr(kwargs)
            assert "supersecret999" not in serialized
            if event == "mcp_endpoint_success":
                continue
            assert "url" not in kwargs, (event, kwargs)
            assert kwargs.get("connector_id") == connector_id, (event, kwargs)
            assert "secret-mcp-host.example.invalid" not in serialized
            assert "private" not in serialized

    @pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
    def test_proxy_retry_and_call_error_logs_omit_url_and_str_e(
        self, monkeypatch, mcp_env, use_async
    ):
        server = mcp_env(RecordingMCPServer(require_session=False))
        server.statuses = [503] * 10
        recorder = LogRecorder()
        monkeypatch.setattr(mcp_proxy, "logger", recorder)
        connector = self._connector()
        proxy = MCPConnectorProxy()

        if use_async:
            result = async_to_sync(proxy.execute_tool)(connector, "remember", {})
        else:
            result = proxy.execute_tool_sync(connector, "remember", {})

        assert result["is_error"]
        names = [event for _, event, _ in recorder.events]
        assert "mcp_endpoint_attempt_failed" in names
        assert "mcp_tool_retry" in names
        assert "mcp_tool_call_error" in names
        self._assert_no_url_or_raw_error(recorder, str(connector.id))
        for _, event, kwargs in recorder.events:
            if event in (
                "mcp_endpoint_attempt_failed",
                "mcp_tool_retry",
                "mcp_tool_call_error",
            ):
                assert kwargs.get("error_type") == "HTTPStatusError"

    @pytest.mark.django_db
    def test_proxy_discovery_init_test_and_oauth_logs_omit_url_and_str_e(
        self, monkeypatch, mcp_env
    ):
        server = mcp_env(RecordingMCPServer(require_session=True))
        server.fail_initialize_status = 500
        recorder = LogRecorder()
        monkeypatch.setattr(mcp_proxy, "logger", recorder)

        def save_noop(loaded_target, fields, expected=None):
            return True

        connector = self._connector(save_if_target_unchanged=save_noop)
        proxy = MCPConnectorProxy()

        # Triggers mcp_init_then_request_failed and mcp_test_connection_failed.
        test_res = proxy.test_connection_sync(connector)
        assert not test_res["success"]

        # Triggers mcp_discovery_error (sync and async).
        monkeypatch.setattr(proxy, "_save_error", lambda *a, **kw: None)
        disc_sync = proxy.discover_tools_sync(connector)
        assert not disc_sync["success"]
        disc_async = async_to_sync(proxy.discover_tools)(connector)
        assert not disc_async["success"]

        # Triggers oauth_header_error with a RuntimeError carrying the secret URL.
        oauth_connector = self._connector(id=connector.id, auth_type="oauth")

        def broken_refresh(_conn, **_kwargs):
            raise RuntimeError(f"refresh failed for {SECRET_URL}")

        monkeypatch.setattr(oauth_client, "get_valid_access_token", broken_refresh)
        with pytest.raises(mcp_proxy.OAuthReauthRequired):
            proxy._build_headers(oauth_connector)

        # Triggers mcp_endpoint_success without logging url.
        server.fail_initialize_status = None
        server.require_session = False
        assert proxy.test_connection_sync(connector)["success"]

        names = [event for _, event, _ in recorder.events]
        assert "mcp_init_then_request_failed" in names
        assert "mcp_test_connection_failed" in names
        assert "mcp_discovery_error" in names
        assert "oauth_header_error" in names
        assert "mcp_endpoint_success" in names
        self._assert_no_url_or_raw_error(recorder, str(connector.id))

        oauth_events = [
            kwargs
            for _, event, kwargs in recorder.events
            if event == "oauth_header_error"
        ]
        assert oauth_events == [
            {"connector_id": str(connector.id), "error_type": "RuntimeError"}
        ]

    def test_mcp_tools_logs_omit_str_e(self, monkeypatch, caplog):
        connector_id = uuid.uuid4()
        connector = SimpleNamespace(
            id=connector_id,
            name="SecretConnector",
            discovered_tools=[{"name": "ping", "inputSchema": {"type": "object"}}],
            enabled_tool_names=[],
        )

        # 1) _build_pydantic_model failure in MCPToolWrapper.__init__.
        def broken_model(name, schema):
            raise ValueError(f"bad schema from {SECRET_URL}")

        monkeypatch.setattr(mcp_tools, "_build_pydantic_model", broken_model)
        with caplog.at_level(logging.WARNING, logger="ee.falcon_ai.mcp_tools"):
            MCPToolWrapper(connector, {"name": "ping"})

        # 2) load_mcp_tools per-tool wrap failure.
        class FakeQuerySet:
            def filter(self, *args, **kwargs):
                return self

            def count(self):
                return 1

            def __iter__(self):
                return iter([connector])

        def fake_filter(**kwargs):
            return FakeQuerySet()

        monkeypatch.setattr(MCPConnector.objects, "filter", fake_filter)

        def broken_wrapper(conn, schema):
            raise RuntimeError(f"wrap boom at {SECRET_URL}")

        monkeypatch.setattr(mcp_tools, "MCPToolWrapper", broken_wrapper)
        with caplog.at_level(logging.WARNING, logger="ee.falcon_ai.mcp_tools"):
            assert load_mcp_tools(object()) == []

        # 3) load_mcp_tools outer failure.
        def broken_filter(**kwargs):
            raise RuntimeError(f"query boom at {SECRET_URL}")

        monkeypatch.setattr(MCPConnector.objects, "filter", broken_filter)
        with caplog.at_level(logging.ERROR, logger="ee.falcon_ai.mcp_tools"):
            assert load_mcp_tools(object()) == []

        assert str(connector_id) in caplog.text
        assert "ValueError" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "secret-mcp-host.example.invalid" not in caplog.text
        assert "supersecret999" not in caplog.text
        assert "bad schema" not in caplog.text
        assert "wrap boom" not in caplog.text
        assert "query boom" not in caplog.text


@pytest.mark.django_db(transaction=True)
class TestSessionCacheEvictionOnDisableOrDelete:
    def _warm_two_connectors(self, user, workspace):
        first = _make_connector(user, workspace, name="ConnectorOne")
        second = _make_connector(user, workspace, name="ConnectorTwo")
        proxy = MCPConnectorProxy()
        assert proxy.test_connection_sync(first)["success"]
        assert proxy.test_connection_sync(second)["success"]
        assert proxy._get_cached_session(first)[0] == "session-1"
        assert proxy._get_cached_session(second)[0] == "session-2"
        assert len(MCPConnectorProxy._session_cache) == 2
        return first, second, proxy

    def test_disabling_connector_via_api_evicts_only_its_cached_sessions(
        self, auth_client, user, workspace, mcp_env
    ):
        mcp_env(RecordingMCPServer(require_session=True))
        with restored_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        ):
            first, second, proxy = self._warm_two_connectors(user, workspace)

        resp = auth_client.patch(
            f"{LIST_URL}{first.id}/", {"is_active": False}, format="json"
        )
        assert resp.status_code == 200
        assert proxy._get_cached_session(first) == (None, None)
        assert proxy._get_cached_session(second)[0] == "session-2"
        assert len(MCPConnectorProxy._session_cache) == 1

    def test_deleting_connector_via_api_evicts_only_its_cached_sessions(
        self, auth_client, user, workspace, mcp_env
    ):
        mcp_env(RecordingMCPServer(require_session=True))
        with restored_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        ):
            first, second, proxy = self._warm_two_connectors(user, workspace)

        resp = auth_client.delete(f"{LIST_URL}{first.id}/")
        assert resp.status_code == 204
        assert proxy._get_cached_session(first) == (None, None)
        assert proxy._get_cached_session(second)[0] == "session-2"
        assert len(MCPConnectorProxy._session_cache) == 1

    def test_hard_delete_evicts_cached_sessions(self, user, workspace, mcp_env):
        mcp_env(RecordingMCPServer(require_session=True))
        with restored_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        ):
            first, second, proxy = self._warm_two_connectors(user, workspace)
            MCPConnector.all_objects.filter(pk=first.pk).delete()

        assert proxy._get_cached_session(first) == (None, None)
        assert proxy._get_cached_session(second)[0] == "session-2"

    def test_queryset_update_disable_evicts_cached_session_on_check(
        self, user, workspace, mcp_env
    ):
        mcp_env(RecordingMCPServer(require_session=True))
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            first, second, proxy = self._warm_two_connectors(user, workspace)
            tool, params, context = _tool_for(first, user, workspace)
            MCPConnector.no_workspace_objects.filter(pk=first.pk).update(
                is_active=False
            )

            result = tool.execute(params, context)

        assert result.is_error
        assert "no longer available" in result.content
        assert proxy._get_cached_session(first) == (None, None)
        assert proxy._get_cached_session(second)[0] == "session-2"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
class TestRecheckEdgeCases:
    def _execute(self, tool, use_async):
        return async_to_sync(tool.async_execute) if use_async else tool.execute

    def test_refusal_on_second_candidate_endpoint_sends_nothing_further(
        self, user, workspace, mcp_env, use_async
    ):
        server = mcp_env(RecordingMCPServer(require_session=False))
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector = _make_connector(
                user, workspace, server_url=BASE_URL, auth_type="none"
            )
            tool, params, context = _tool_for(connector, user, workspace)
            execute = self._execute(tool, use_async)

            # First candidate returns 404 (triggers fallback to /mcp) and
            # disables the connector before the second candidate is tried.
            def disable():
                MCPConnector.no_workspace_objects.filter(pk=connector.pk).update(
                    is_active=False
                )

            server.status_by_url[BASE_URL] = 404
            server.on_url[BASE_URL] = disable

            result = execute(params, context)

        assert result.is_error
        assert "no longer available" in result.content
        assert [call["url"] for call in server.calls] == [BASE_URL]

    @pytest.mark.parametrize(
        "removed_target", ["connector-workspace", "turn-workspace"]
    )
    def test_workspace_membership_removal_on_fallback_blocks_reinit(
        self, user, workspace, mcp_env, use_async, removed_target
    ):
        server = mcp_env(RecordingMCPServer(require_session=True))
        org = user.organization
        turn_workspace = _other_workspace(user)
        member = _member_of(org, [workspace, turn_workspace])
        target_ws = (
            workspace if removed_target == "connector-workspace" else turn_workspace
        )

        with restored_workspace_context(
            workspace=workspace, organization=org, user=member
        ):
            connector = _make_connector(user, workspace)
            tool, params, _ = _tool_for(connector, member, workspace)
            context = ToolContext(
                user=member, organization=org, workspace=turn_workspace
            )
            execute = self._execute(tool, use_async)

            # Warm session-1.
            assert execute(params, context).content == "stored"
            assert server.issued == ["session-1"]
            server.calls.clear()

            # Cached session returns 404 (triggers fresh session fallback)
            # while member loses WorkspaceMembership on target_ws.
            def remove_membership():
                WorkspaceMembership.no_workspace_objects.filter(
                    user_id=member.id, workspace_id=target_ws.id
                ).update(is_active=False)

            server.statuses = [404]
            server.on_call = remove_membership

            result = execute(params, context)

        assert result.is_error
        assert "no longer available" in result.content
        assert [call["method"] for call in server.calls] == ["tools/call"]
        assert server.issued == ["session-1"]

    def test_recheck_raising_before_send_aborts_without_sending(
        self, user, workspace, monkeypatch, mcp_env, use_async
    ):
        server = mcp_env(RecordingMCPServer(require_session=False))
        recorder = LogRecorder()
        monkeypatch.setattr(mcp_proxy, "logger", recorder)
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector = _make_connector(user, workspace, server_url=SECRET_URL)
            tool, params, context = _tool_for(connector, user, workspace)
            execute = self._execute(tool, use_async)

            def raise_recheck(ctx):
                raise RuntimeError(f"db down for {SECRET_URL}")

            monkeypatch.setattr(tool, "_check_attempt", raise_recheck)
            result = execute(params, context)

        assert result.is_error
        assert server.calls == []
        assert "secret-mcp-host.example.invalid" not in result.content
        assert "db down" not in result.content
        error_logs = [
            kwargs
            for _, event, kwargs in recorder.events
            if event == "mcp_tool_call_error"
        ]
        assert error_logs == [
            {
                "connector_id": str(connector.id),
                "tool": "remember",
                "error_type": "RuntimeError",
            }
        ]

    def test_recheck_raising_on_retry_aborts_without_resending(
        self, user, workspace, monkeypatch, mcp_env, use_async
    ):
        server = mcp_env(RecordingMCPServer(require_session=False))
        recorder = LogRecorder()
        monkeypatch.setattr(mcp_proxy, "logger", recorder)
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            connector = _make_connector(user, workspace)
            tool, params, context = _tool_for(connector, user, workspace)
            execute = self._execute(tool, use_async)

            server.statuses = [503]
            attempts = 0
            real_check = tool._check_attempt

            def fail_on_second(ctx):
                nonlocal attempts
                attempts += 1
                if attempts == 2:
                    raise RuntimeError(f"recheck failed at {SECRET_URL}")
                return real_check(ctx)

            monkeypatch.setattr(tool, "_check_attempt", fail_on_second)
            result = execute(params, context)

        assert result.is_error
        assert len(server.calls) == 1
        assert "secret-mcp-host.example.invalid" not in result.content
        assert any(
            event == "mcp_tool_call_error"
            and kwargs.get("error_type") == "RuntimeError"
            and kwargs.get("connector_id") == str(connector.id)
            and "error" not in kwargs
            for _, event, kwargs in recorder.events
        )

    @pytest.mark.parametrize(
        "fail_on_check,want_methods",
        [
            (2, ["tools/call"]),
            (3, ["tools/call", "initialize"]),
        ],
        ids=["before-initialize", "before-notification"],
    )
    def test_recheck_raising_during_init_does_not_fall_back_to_next_endpoint(
        self,
        user,
        workspace,
        monkeypatch,
        mcp_env,
        use_async,
        fail_on_check,
        want_methods,
    ):
        server = mcp_env(RecordingMCPServer(require_session=True))
        recorder = LogRecorder()
        monkeypatch.setattr(mcp_proxy, "logger", recorder)
        org = user.organization
        with restored_workspace_context(
            workspace=workspace, organization=org, user=user
        ):
            # Two candidate endpoints: BASE_URL and BASE_URL + "/mcp".
            connector = _make_connector(
                user, workspace, server_url=BASE_URL, auth_type="none"
            )
            tool, params, context = _tool_for(connector, user, workspace)
            execute = self._execute(tool, use_async)

            checks = 0
            real_check = tool._check_attempt

            def fail_during_init(ctx):
                nonlocal checks
                checks += 1
                if checks == fail_on_check:
                    raise RuntimeError(f"init recheck error {SECRET_URL}")
                return real_check(ctx)

            monkeypatch.setattr(tool, "_check_attempt", fail_during_init)
            result = execute(params, context)

        assert result.is_error
        # Only BASE_URL was contacted up to the failing recheck; the second
        # candidate endpoint (/mcp) was never contacted.
        assert all(call["url"] == BASE_URL for call in server.calls)
        assert [call["method"] for call in server.calls] == want_methods
        assert any(
            event == "mcp_tool_call_error"
            and kwargs.get("error_type") == "RuntimeError"
            and kwargs.get("connector_id") == str(connector.id)
            and "error" not in kwargs
            for _, event, kwargs in recorder.events
        )

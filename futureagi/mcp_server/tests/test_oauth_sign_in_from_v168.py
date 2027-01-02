"""An MCP sign-in approved on v1.68.0 keeps its tools over an update.

In v1.68.0 ``observability`` included the five online evaluation writes. They
have the group ``observability_eval_writes`` now, which every new sign-in
approves on its own. A sign-in from before holds both groups, at the first call
and after every refresh, on the MCP client route (/token) and on the direct
route (/mcp/oauth/token/).

The old tokens and cache records are written out here field by field, as
v1.68.0 stored them.
"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache

from mcp_server.models.connection import MCPConnection
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    REFRESH_PREFIX,
    _access_hash_key,
    _access_token_hash,
    _refresh_token_hash,
)
from mcp_server.oauth_utils import (
    SCOPE_VERSION,
    _get_fernet,
    decrypt_oauth_token,
    widen_pre_split_scopes,
)
from mcp_server.tests.test_oauth_observability_scope_consent import (
    EVAL_WRITE_TOOLS,
    OBSERVABILITY_WRITE_TOOLS,
    findable_names,
)
from mcp_server.tests.test_oauth_provider import V1_68_GROUPS
from mcp_server.tests.test_oauth_revocation_enforcement import (
    _approve_legacy_code,
    _approve_sdk_code,
    _create_legacy_client,
    _exchange_legacy_code,
    _exchange_sdk_code,
    _mcp_bearer_session,
    _oauth_app,
    _refresh_legacy_token,
    _register_sdk_client,
)
from tfc.tests.sign_in import sign_in
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.project import Project

DATABASE = [pytest.mark.django_db(transaction=True)]
ROUTES = pytest.mark.parametrize("route", ["client", "direct"])


def _seal(payload: dict) -> str:
    return _get_fernet().encrypt(json.dumps(payload, sort_keys=True).encode()).decode()


def _v168_tokens(connection, client_id, scopes, **access_claims):
    now = datetime.now(UTC)
    shared = {
        "user_id": str(connection.user_id),
        "org_id": str(connection.organization_id),
        "client_id": client_id,
        "scope": scopes,
        "session_hash": connection.user.get_session_auth_hash(),
        "connection_id": str(connection.pk),
        "connection_generation": "0",
    }
    access = _seal(
        {
            **shared,
            **access_claims,
            "type": "mcp_oauth",
            "workspace_id": str(connection.workspace_id),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
        }
    )
    refresh = _seal(
        {
            **shared,
            "type": "mcp_refresh_scoped",
            "issued_at": now.isoformat(),
            "expires_at": (now + timedelta(days=30)).isoformat(),
        }
    )
    return access, refresh


class _SignIn:
    """The tokens an MCP client holds, and how it refreshes them."""

    def __init__(self, monkeypatch, route, client, access, refresh):
        self.monkeypatch = monkeypatch
        self.route = route
        self.client = client
        self.access = access
        self.refresh_token = refresh

    async def refresh(self, scope: str | None = None) -> list[str]:
        """Refresh the tokens and return the groups that the reply names."""
        if self.route == "direct":
            response = await sync_to_async(_refresh_legacy_token)(
                self.client, self.refresh_token
            )
            assert response.status_code == 200, response.data
            issued = response.data
        else:
            form = {
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
                "client_id": self.client["client_id"],
                "client_secret": self.client["client_secret"],
            }
            if scope is not None:
                form["scope"] = scope
            async with _oauth_http(self.monkeypatch) as http:
                response = await http.post("/token", data=form)
            assert response.status_code == 200, response.text
            issued = response.json()
        self.access = issued["access_token"]
        self.refresh_token = issued["refresh_token"]
        # /mcp/oauth/token/ puts commas between the groups, /token spaces.
        return issued["scope"].replace(",", " ").split()

    async def eval_write_tools(self) -> set[str]:
        async with _mcp_bearer_session(self.monkeypatch, self.access) as session:
            return await findable_names(session) & EVAL_WRITE_TOOLS

    async def observability_writes(self) -> set[str]:
        async with _mcp_bearer_session(self.monkeypatch, self.access) as session:
            return await findable_names(session) & OBSERVABILITY_WRITE_TOOLS

    async def create_alert_rule(self) -> dict:
        async with _mcp_bearer_session(self.monkeypatch, self.access) as session:
            result = await session.call_tool(
                "run_write_tool", {"name": "create_alert_rule", "arguments": {}}
            )
            assert result.isError is True, result
            return result.structuredContent["error"]

    async def pause(self, task):
        """Call pause_eval_task on a running task and return the tool's answer."""
        await EvalTask.no_workspace_objects.filter(pk=task.pk).aupdate(
            status=EvalTaskStatus.RUNNING
        )
        with patch("tracer.views.eval_task.signal_pause_eval_task_workflow"):
            async with _mcp_bearer_session(self.monkeypatch, self.access) as session:
                return await session.call_tool(
                    "pause_eval_task", {"eval_task_id": str(task.pk)}
                )


def _oauth_http(monkeypatch):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_oauth_app(monkeypatch)),
        base_url="http://testserver",
    )


async def _v168_sign_in(monkeypatch, route, user, workspace, scopes) -> _SignIn:
    connection = await sync_to_async(MCPConnection.no_workspace_objects.create)(
        user=user,
        organization=user.organization,
        workspace=workspace,
        is_active=True,
    )
    if route == "direct":
        client = await sync_to_async(_create_legacy_client)()
        access, refresh = _v168_tokens(
            connection, client["client_id"], scopes, db_backed=True
        )
        await MCPConnection.no_workspace_objects.filter(pk=connection.pk).aupdate(
            oauth_token_encrypted=access,
            oauth_token_expires_at=datetime.now(UTC) + timedelta(hours=1),
            oauth_refresh_token_encrypted=refresh,
        )
        return _SignIn(monkeypatch, route, client, access, refresh)

    async with _oauth_http(monkeypatch) as http:
        client = await _register_sdk_client(http)
    access, refresh = _v168_tokens(
        connection,
        client["client_id"],
        scopes,
        grant_id="grant-from-v168",
        cache_backed=True,
    )
    expires_at = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    shared = {
        "client_id": client["client_id"],
        "scopes": scopes,
        "user_id": str(user.id),
        "organization_id": str(user.organization_id),
        "workspace_id": str(workspace.id),
        "connection_id": str(connection.pk),
        "connection_generation": "0",
        "api_key_id": None,
        "grant_id": "grant-from-v168",
    }
    cache.set(
        f"{ACCESS_PREFIX}{access}",
        {
            **shared,
            "token": access,
            "expires_at": expires_at,
            "resource": None,
            "cache_backed": True,
            "refresh_token_hash": _refresh_token_hash(refresh),
        },
        3600,
    )
    cache.set(_access_hash_key(_access_token_hash(access)), True, 3600)
    cache.set(
        f"{REFRESH_PREFIX}{refresh}",
        {
            **shared,
            "token": refresh,
            "expires_at": None,
            "access_token_hash": _access_token_hash(access),
            "access_expires_at": expires_at,
            "session_hash": user.get_session_auth_hash(),
        },
        3600,
    )
    return _SignIn(monkeypatch, route, client, access, refresh)


async def _new_sign_in(monkeypatch, route, user, workspace, groups) -> _SignIn:
    person = await sync_to_async(sign_in)(user, workspace=workspace)
    if route == "direct":
        client = await sync_to_async(_create_legacy_client)()
        code = await sync_to_async(_approve_legacy_code)(person, client, groups)
        issued = await sync_to_async(_exchange_legacy_code)(client, code)
        assert issued.status_code == 200, issued.data
        tokens = issued.data
    else:
        async with _oauth_http(monkeypatch) as http:
            client = await _register_sdk_client(http)
            code = await _approve_sdk_code(http, client, person, groups)
            issued = await _exchange_sdk_code(http, client, code)
        assert issued.status_code == 200, issued.text
        tokens = issued.json()
    return _SignIn(
        monkeypatch, route, client, tokens["access_token"], tokens["refresh_token"]
    )


@pytest.fixture
def eval_task(user, workspace):
    project = Project.objects.create(
        name="Online evaluations",
        organization=user.organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    return EvalTask.objects.create(
        project=project,
        name="Running online evaluation",
        filters={},
        sampling_rate=100,
        spans_limit=100,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.RUNNING,
    )


async def _assert_pauses(sign_in_, task):
    assert await sign_in_.eval_write_tools() == EVAL_WRITE_TOOLS
    result = await sign_in_.pause(task)
    assert result.isError is False, result
    stored = await EvalTask.no_workspace_objects.aget(pk=task.pk)
    assert stored.status == EvalTaskStatus.PAUSED


async def _assert_refused(sign_in_, task):
    assert await sign_in_.eval_write_tools() == set()
    result = await sign_in_.pause(task)
    assert result.isError is True, result
    error = result.structuredContent["error"]
    assert error["code"] == "FORBIDDEN"
    assert error["details"] == {"required_scope": "observability_eval_writes"}
    stored = await EvalTask.no_workspace_objects.aget(pk=task.pk)
    assert stored.status == EvalTaskStatus.RUNNING


class TestSignInFromV168:
    pytestmark = DATABASE

    @ROUTES
    async def test_keeps_the_evaluation_tools_over_refreshes(
        self, monkeypatch, user, workspace, eval_task, route
    ):
        old = await _v168_sign_in(
            monkeypatch, route, user, workspace, ["context", "observability"]
        )

        await _assert_pauses(old, eval_task)
        for _ in range(2):
            await old.refresh()
            await _assert_pauses(old, eval_task)

    @ROUTES
    async def test_newer_writes_of_the_group_need_a_new_sign_in(
        self, monkeypatch, user, workspace, route
    ):
        old = await _v168_sign_in(
            monkeypatch, route, user, workspace, ["context", "observability"]
        )

        for _ in range(2):
            assert await old.observability_writes() == EVAL_WRITE_TOOLS
            error = await old.create_alert_rule()
            assert error["code"] == "FORBIDDEN"
            assert "Sign in to the MCP server again" in error["message"]
            await old.refresh()

    @pytest.mark.parametrize(
        "extra", [[], ["observability_eval_writes"]], ids=["old list", "new list"]
    )
    async def test_keeps_them_when_the_client_names_its_scopes_at_each_refresh(
        self, monkeypatch, user, workspace, eval_task, extra
    ):
        old = await _v168_sign_in(
            monkeypatch, "client", user, workspace, list(V1_68_GROUPS)
        )

        for _ in range(3):
            await old.refresh(scope=" ".join([*V1_68_GROUPS, *extra]))
            await _assert_pauses(old, eval_task)

    # An MCP client compares the groups in the reply with those it asked for,
    # and refuses tokens that name another one.
    @pytest.mark.parametrize(
        "route,sent",
        [
            ("client", None),
            ("client", "context observability"),
            ("client", "context observability observability_eval_writes"),
            ("direct", None),
        ],
    )
    async def test_a_refresh_names_the_groups_of_the_sign_in(
        self, monkeypatch, user, workspace, route, sent
    ):
        approved = ["context", "observability"]
        old = await _v168_sign_in(monkeypatch, route, user, workspace, approved)

        for _ in range(2):
            assert await old.refresh(scope=sent) == approved
            for token in (old.access, old.refresh_token):
                payload = decrypt_oauth_token(token)
                assert payload["scope"] == approved
                assert "scope_version" not in payload

    @ROUTES
    async def test_without_observability_gets_nothing_new(
        self, monkeypatch, user, workspace, eval_task, route
    ):
        old = await _v168_sign_in(
            monkeypatch, route, user, workspace, ["context", "datasets"]
        )

        await _assert_refused(old, eval_task)
        await old.refresh()
        await _assert_refused(old, eval_task)
        assert decrypt_oauth_token(old.access)["scope"] == ["context", "datasets"]

    async def test_a_tool_switched_off_stays_off(self, monkeypatch, user, workspace):
        old = await _v168_sign_in(
            monkeypatch, "client", user, workspace, ["observability"]
        )
        connection = await MCPConnection.no_workspace_objects.aget(user=user)
        await MCPToolGroupConfig.no_workspace_objects.aupdate_or_create(
            connection=connection, defaults={"disabled_tools": ["pause_eval_task"]}
        )

        assert await old.eval_write_tools() == EVAL_WRITE_TOOLS - {"pause_eval_task"}


class TestNewSignIn:
    pytestmark = DATABASE

    @ROUTES
    async def test_holds_only_what_the_person_approved(
        self, monkeypatch, user, workspace, eval_task, route
    ):
        new = await _new_sign_in(monkeypatch, route, user, workspace, ["observability"])

        await _assert_refused(new, eval_task)
        for _ in range(2):
            await new.refresh()
            await _assert_refused(new, eval_task)
            for token in (new.access, new.refresh_token):
                payload = decrypt_oauth_token(token)
                assert payload["scope"] == ["observability"]
                assert payload["scope_version"] == SCOPE_VERSION

    @ROUTES
    async def test_with_the_evaluation_writes_keeps_them_over_a_refresh(
        self, monkeypatch, user, workspace, eval_task, route
    ):
        new = await _new_sign_in(
            monkeypatch,
            route,
            user,
            workspace,
            ["observability", "observability_eval_writes"],
        )

        await _assert_pauses(new, eval_task)
        assert await new.refresh() == ["observability", "observability_eval_writes"]
        await _assert_pauses(new, eval_task)


@pytest.mark.parametrize(
    "scopes,held",
    [
        (["observability"], ["observability", "observability_eval_writes"]),
        (
            ["observability_eval_writes", "observability"],
            ["observability_eval_writes", "observability"],
        ),
        (["context"], ["context"]),
        ([], []),
    ],
)
def test_widened_scopes(scopes, held):
    given = list(scopes)
    assert widen_pre_split_scopes(scopes) == held
    assert scopes == given

"""While run_sql and dashboard calls wait for their values, other calls are answered.

The query job stays queued until the test finishes it, so the order of the answers
does not depend on the speed of the machine. ``ANSWER_SECONDS`` only ends a run in
which the second call is stuck.
"""

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import SyncToAsync, sync_to_async
from channels.db import database_sync_to_async
from django.utils import timezone
from rest_framework.response import Response

from accounts.models.user import OrgApiKey
from ai_tools.base import ToolContext
from ai_tools.registry import registry as in_app_tools
from ee.falcon_ai.agent import _FALCON_DB_TOOL_MAX_WORKERS, AgentLoop
from mcp_server import mcp_app
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.sql_query import SQLExecution
from tracer.utils.agent_wait import MAX_WAITING_CALLS, place_to_wait
from tracer.views import dashboard, sql_query

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]

ANSWER_SECONDS = 60


@pytest.fixture
def project(user, workspace):
    return Project.no_workspace_objects.create(
        name=f"sql-wait-{uuid4().hex[:8]}",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def job_wait(monkeypatch):
    """Set once run_sql sleeps in its wait; the job is never sent to a worker."""
    waiting = threading.Event()

    def sleep(seconds):
        waiting.set()
        time.sleep(seconds)

    monkeypatch.setattr(sql_query, "sleep", sleep)
    # The job ends the wait, not the clock.
    monkeypatch.setattr(sql_query, "MCP_WAIT_SECONDS", 20 * ANSWER_SECONDS)
    with (
        patch("tracer.sql_workbench.service.connection_config"),
        patch("tracer.sql_workbench.tasks.execute_sql.apply_async"),
    ):
        yield waiting


def _query(project):
    now = timezone.now()
    return {
        "project_id": str(project.id),
        "sql": "SELECT count() AS n FROM spans",
        "start": (now - timedelta(hours=1)).isoformat(),
        "end": now.isoformat(),
    }


def _finish_jobs():
    SQLExecution.objects.filter(state="queued").update(
        state="succeeded",
        finished_at=timezone.now(),
        result={
            "columns": [{"name": "n", "type": "UInt64"}],
            "rows": [[3]],
            "row_count": 1,
            "elapsed_ms": 2,
            "truncated": False,
        },
    )


def _off_shared_thread(read):
    """The test's own database work, away from a thread run_sql may hold."""
    return database_sync_to_async(read, thread_sensitive=False)()


@asynccontextmanager
async def _waiting_call(call, waiting):
    """Run ``call`` until it waits for its job; finish the job on the way out."""
    task = asyncio.create_task(call)
    try:
        async with asyncio.timeout(ANSWER_SECONDS):
            # Polled on the loop: a thread of its own could hide a busy executor.
            while not waiting.is_set() and not task.done():
                await asyncio.sleep(0.01)
        assert waiting.is_set(), "run_sql answered without waiting for its job"
        yield task
    finally:
        await _off_shared_thread(_finish_jobs)
        await asyncio.wait({task}, timeout=ANSWER_SECONDS)


async def _still_waiting(task):
    states = await _off_shared_thread(
        lambda: list(SQLExecution.objects.values_list("state", flat=True))
    )
    return not task.done() and states == ["queued"]


@asynccontextmanager
async def _mcp_client(user, workspace):
    key = await sync_to_async(OrgApiKey.objects.create)(
        name="run_sql wait",
        api_key=f"wait-{uuid4().hex}",
        secret_key=uuid4().hex,
        organization_id=workspace.organization_id,
        workspace=workspace,
        user=user,
        type="mcp",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
        base_url="http://localhost",
        headers={
            "X-Api-Key": key.api_key,
            "X-Secret-Key": key.secret_key,
            "Accept": "application/json, text/event-stream",
        },
    ) as client:
        yield client


async def _mcp_call(client, name, arguments):
    response = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": uuid4().hex,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert not result["isError"], result
    return result["structuredContent"]


@pytest.mark.parametrize("same_client", [True, False], ids=["same key", "other key"])
async def test_mcp_call_is_answered_while_run_sql_waits(
    user, workspace, project, job_wait, monkeypatch, same_client
):
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    async with (
        mcp_app._session_manager.run(),
        _mcp_client(user, workspace) as client,
        _mcp_client(user, workspace) as other_client,
    ):
        run_sql = _mcp_call(client, "run_sql", _query(project))
        async with _waiting_call(run_sql, job_wait) as first:
            second = await asyncio.wait_for(
                _mcp_call(client if same_client else other_client, "list_projects", {}),
                ANSWER_SECONDS,
            )
            assert str(project.id) in json.dumps(second)
            assert await _still_waiting(first)
        assert first.result()["result"]["rows"] == [[3]]


def _agent(user, workspace):
    context = ToolContext(
        user=user, organization=user.organization, workspace=workspace
    )
    context.interactive_falcon_socket = True
    return AgentLoop(context, conversation=None)


async def test_in_app_call_is_answered_while_run_sql_waits(
    user, workspace, project, job_wait
):
    # Like a chat socket, this caller has no thread of its own.
    assert SyncToAsync.thread_sensitive_context.get(None) is None
    agent, other_agent = _agent(user, workspace), _agent(user, workspace)
    run_sql = agent._execute_tool(in_app_tools.get("run_sql"), _query(project))
    async with _waiting_call(run_sql, job_wait) as first:
        for caller in (agent, other_agent):
            second = await asyncio.wait_for(
                caller._execute_tool(in_app_tools.get("list_projects"), {}),
                ANSWER_SECONDS,
            )
            assert not second.is_error and str(project.id) in second.content
        # The socket's own reads share one thread; run_sql must not hold it.
        assert await asyncio.wait_for(
            database_sync_to_async(
                Project.no_workspace_objects.filter(id=project.id).exists
            )(),
            ANSWER_SECONDS,
        )
        assert await _still_waiting(first)
    assert first.result().data["result"]["rows"] == [[3]]


async def test_second_run_sql_of_one_user_is_refused_without_waiting(
    user, workspace, project, job_wait
):
    agent, tool = _agent(user, workspace), in_app_tools.get("run_sql")
    async with _waiting_call(
        agent._execute_tool(tool, _query(project)), job_wait
    ) as first:
        second = await asyncio.wait_for(
            agent._execute_tool(tool, _query(project)), ANSWER_SECONDS
        )
        assert second.is_error and "already have a query running" in second.content
        assert await _still_waiting(first)
    assert not first.result().is_error


@pytest.fixture
def running_charts(monkeypatch):
    """Dashboard queries stay pending until ``finished`` is set."""
    finished = threading.Event()

    def read(*_args, **_kwargs):
        if finished.is_set():
            return Response(
                {"result": {"metrics": [{"name": "cost"}], "query_status": "complete"}}
            )
        return Response({"result": {"metrics": [], "query_status": "pending"}})

    monkeypatch.setattr(
        dashboard.DashboardWidgetViewSet, "_execute_ch_query_config_inner", read
    )
    monkeypatch.setattr(dashboard, "MCP_PENDING_WAIT_SECONDS", 20 * ANSWER_SECONDS)
    yield finished
    finished.set()


async def test_in_app_calls_beyond_the_waiting_places_are_answered_at_once(
    user, workspace, project, job_wait, running_charts
):
    agent = _agent(user, workspace)
    chart = {
        "time_range": {"preset": "7D"},
        "metrics": [{"name": "cost", "type": "system_metric"}],
    }
    # As many calls as the agent has threads: without a limit they hold them all.
    calls = [
        asyncio.create_task(
            agent._execute_tool(in_app_tools.get("query_dashboard_metrics"), chart)
        )
        for _ in range(_FALCON_DB_TOOL_MAX_WORKERS)
    ]
    try:
        async with asyncio.timeout(ANSWER_SECONDS):
            while sum(call.done() for call in calls) < len(calls) - MAX_WAITING_CALLS:
                await asyncio.sleep(0.01)
            job = await agent._execute_tool(
                in_app_tools.get("run_sql"), _query(project)
            )
            projects = await agent._execute_tool(in_app_tools.get("list_projects"), {})
        answered = [call.result() for call in calls if call.done()]
        assert len(answered) == len(calls) - MAX_WAITING_CALLS
        for answer in answered:
            assert not answer.is_error
            assert "Repeat the same query_dashboard_metrics call" in answer.content

        # The two kinds of calls share the places: this one never waited.
        assert not job_wait.is_set()
        assert not job.is_error and job.data["state"] == "queued"
        assert "call get_sql_result with id" in job.data["error"]
        assert job.data["id"] in job.data["error"]
        assert not projects.is_error and str(project.id) in projects.content
    finally:
        running_charts.set()
        await asyncio.wait(calls, timeout=ANSWER_SECONDS)
    waited = [call.result() for call in calls if call.result() not in answered]
    assert len(waited) == MAX_WAITING_CALLS
    assert all('"complete"' in json.dumps(call.data) for call in waited)
    # Every place is free again.
    with place_to_wait() as may_wait:
        assert may_wait


def test_a_wait_that_fails_gives_its_place_back():
    for _ in range(MAX_WAITING_CALLS + 1):
        with pytest.raises(RuntimeError), place_to_wait() as may_wait:
            assert may_wait
            raise RuntimeError

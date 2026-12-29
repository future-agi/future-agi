"""Regression tests for Falcon connector retries, dataset pagination/appends, memory budgets, and conversation attachments."""

import asyncio
import json
import re
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import ValidationError

from ai_tools.base import ToolContext
from ai_tools.generated import render_result
from ai_tools.registry import registry as falcon_registry
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.context_manager import ContextManager
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import Conversation, FalconFile, Message
from ee.falcon_ai.prompt_builder import PromptBuilder
from ee.falcon_ai.serializers_memory import FalconMemoryCreateSerializer
from ee.falcon_ai.tools.context.save_memory import SaveMemoryInput, SaveMemoryTool
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row


def _make_connector(transport="streamable_http", tools_cache=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        name="demo-connector",
        server_url="https://connector.example.test/mcp",
        transport=transport,
        auth_type="none",
        auth_header_name="",
        auth_header_value="",
        oauth_access_token="",
        tools_cache=tools_cache or [],
    )


def _http_502(url="https://connector.example.test/mcp"):
    request = httpx.Request("POST", url)
    response = httpx.Response(502, request=request)
    return httpx.HTTPStatusError("Bad Gateway", request=request, response=response)


# ── MCP connector ambiguous-outcome retry guards ────────────────────────────


def test_mcp_connector_sync_does_not_replay_write_after_502():
    proxy = MCPConnectorProxy()
    connector = _make_connector()
    calls = {"count": 0}

    def fake_post(url, payload, headers, timeout=None):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _http_502(url)
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {"content": [{"type": "text", "text": "created"}]},
        }

    with patch.object(proxy, "_post_jsonrpc", side_effect=fake_post):
        result = proxy.execute_tool_sync(connector, "create_ticket", {"title": "t1"})

    assert calls["count"] == 1
    assert result["is_error"] is True
    assert "outcome is unknown" in result["content"].lower()


def test_mcp_connector_async_does_not_replay_write_after_502():
    proxy = MCPConnectorProxy()
    connector = _make_connector()
    calls = {"count": 0}

    async def fake_async_post(url, payload, headers, timeout=None):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _http_502(url)
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {"content": [{"type": "text", "text": "created"}]},
        }

    with patch.object(proxy, "_async_post_jsonrpc", side_effect=fake_async_post):
        result = asyncio.run(
            proxy.execute_tool(connector, "create_ticket", {"title": "t1"})
        )

    assert calls["count"] == 1
    assert result["is_error"] is True
    assert "outcome is unknown" in result["content"].lower()


def test_mcp_connector_sse_does_not_fallback_to_second_url_on_502():
    proxy = MCPConnectorProxy()
    connector = _make_connector(transport="sse")
    attempted_urls = []

    def fake_post(url, payload, headers, timeout=None):
        attempted_urls.append(url)
        raise _http_502(url)

    with (
        patch.object(
            proxy,
            "_get_endpoint_urls",
            return_value=[
                "https://connector.example.test/sse",
                "https://connector.example.test/mcp",
            ],
        ),
        patch.object(proxy, "_post_jsonrpc", side_effect=fake_post),
    ):
        result = proxy.execute_tool_sync(connector, "create_ticket", {"title": "t1"})

    assert len(attempted_urls) == 1
    assert result["is_error"] is True
    assert "outcome is unknown" in result["content"].lower()


def test_mcp_connector_retries_idempotent_tool_after_502():
    proxy = MCPConnectorProxy()
    connector = _make_connector(
        tools_cache=[
            {"name": "get_ticket", "annotations": {"readOnlyHint": True}},
        ]
    )
    calls = {"count": 0}

    def fake_post(url, payload, headers, timeout=None):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _http_502(url)
        return {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {"content": [{"type": "text", "text": "ticket-123"}]},
        }

    with (
        patch.object(proxy, "_post_jsonrpc", side_effect=fake_post),
        patch("ee.falcon_ai.mcp_proxy.time.sleep"),
    ):
        result = proxy.execute_tool_sync(connector, "get_ticket", {"id": "123"})

    assert calls["count"] == 2
    assert result["is_error"] is False
    assert result["content"] == "ticket-123"


# ── Exact dataset cursor preview trimming ───────────────────────────────────


def test_exact_dataset_cursor_withheld_when_preview_trimmed_and_full_traversal_succeeds():
    rows = [
        {"row_id": f"row-{i:02d}", "input": f"r{i:02d}-" + ("x" * 796)}
        for i in range(11)
    ]

    def fetch_exact_page(page_index: int, page_size: int):
        start = page_index * page_size
        page_rows = rows[start : start + page_size]
        has_more = start + page_size < len(rows)
        next_cursor = f"cursor-after-{start + len(page_rows)}" if has_more else None
        return {
            "metadata": {
                "dataset_name": "synthetic-11",
                "total_rows": len(rows),
                "page_size": page_size,
                "current_page_index": page_index,
                "has_more": has_more,
                "next_page_index": page_index + 1 if has_more else None,
                "next_cursor": next_cursor,
                "is_exact": True,
                "snapshot_bound": True,
            },
            "table": page_rows,
        }

    # Request page 0 with page_size=10 -> exceeds 5,500-char render budget
    oversized_rendered = render_result(fetch_exact_page(page_index=0, page_size=10))
    json_part, _, notice = oversized_rendered.partition("\n[")
    parsed = json.loads(json_part)
    assert len(parsed["table"]) < 10
    assert parsed["metadata"]["next_cursor"] is None
    assert parsed["metadata"]["next_page_index"] is None
    assert parsed["metadata"]["is_exact"] is False
    assert "cursor-after-10" not in oversized_rendered
    assert "page_index=0" in notice

    # Follow restart guidance with a smaller page size that fits cleanly
    smaller_size = len(parsed["table"])
    seen_ids = []
    page_index = 0
    while True:
        rendered = render_result(
            fetch_exact_page(page_index=page_index, page_size=smaller_size)
        )
        assert "\n[" not in rendered
        page_payload = json.loads(rendered)
        assert page_payload["metadata"]["is_exact"] is True
        seen_ids.extend(r["row_id"] for r in page_payload["table"])
        if not page_payload["metadata"]["next_cursor"]:
            break
        page_index = page_payload["metadata"]["next_page_index"]

    assert len(seen_ids) == 11
    assert len(set(seen_ids)) == 11
    assert seen_ids == [f"row-{i:02d}" for i in range(11)]


# ── Workspace memory size limits & prompt budget preservation ───────────────


def test_memory_value_limit_enforced_in_serializer_and_tool():
    from ee.falcon_ai import prompt_builder as pb

    limit = getattr(pb, "MAX_MEMORY_VALUE_CHARS", 4000)
    oversized = "m" * (limit + 1)

    serializer = FalconMemoryCreateSerializer(
        data={"key": "runbook", "value": oversized}
    )
    assert not serializer.is_valid()
    assert "value" in serializer.errors

    tool = SaveMemoryTool()
    with pytest.raises(ValidationError):
        SaveMemoryInput(key="runbook", value=oversized)

    bypass_params = SimpleNamespace(key="runbook", value=oversized)
    with patch(
        "ee.falcon_ai.tools.context.save_memory.memory_write_denial",
        return_value=None,
    ):
        result = tool.execute(
            bypass_params,
            ToolContext(user=None, organization=None, workspace=None),
        )
    assert result.is_error is True
    assert str(limit) in result.content


def test_memory_section_capped_to_preserve_recent_chat_and_stay_within_budget():
    cm = ContextManager()
    builder = PromptBuilder()
    history = [
        {"role": "user", "content": "I choose Option B for the deployment target."},
        {"role": "assistant", "content": "Noted — you chose Option B."},
    ]
    followup = "Which option did I choose?"
    base_prompt = builder.build(
        mode="general",
        skill=None,
        memories=[],
        tools=[],
        context="",
        workspace_name="ws",
        user_email="user@example.com",
    )

    # Reduced test budget that fits base prompt + preceding exchange + follow-up,
    # but NOT a huge stored runbook memory.
    needed_tokens = (
        cm._estimate_tokens(base_prompt)
        + cm._estimate_tokens(history[0]["content"])
        + cm._estimate_tokens(history[1]["content"])
        + cm._estimate_tokens(followup)
        + 120
    )
    cm.MAX_HISTORY_TOKENS = needed_tokens

    huge_memories = [{"key": "ops_runbook", "value": "STEP " * 3000}]
    mem_budget = cm.memory_char_budget(
        base_system_prompt=base_prompt,
        history=history,
        user_message=followup,
    )
    system_prompt = builder.build(
        mode="general",
        skill=None,
        memories=huge_memories,
        tools=[],
        context="",
        workspace_name="ws",
        user_email="user@example.com",
        memory_char_budget=mem_budget,
    )
    messages = cm.prepare_messages(system_prompt, history, followup)

    assert cm.estimate_messages_tokens(messages) <= cm.MAX_HISTORY_TOKENS
    joined_history = " ".join(m["content"] for m in messages if m["role"] != "system")
    assert "Option B" in joined_history


def test_prepare_messages_raises_when_required_prompt_exceeds_budget():
    from ee.falcon_ai import context_manager as cm_mod

    budget_err = getattr(cm_mod, "PromptBudgetExceededError", ValueError)
    cm = ContextManager()
    cm.MAX_HISTORY_TOKENS = 50
    with pytest.raises(budget_err):
        cm.prepare_messages("s" * 500, [], "hello")


# ── Timed Falcon dataset append reconciliation ──────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_timed_out_falcon_dataset_append_reconciles_without_duplicate_rows(
    user, workspace
):
    dataset = Dataset.objects.create(
        name="Timed append dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
    )
    Column.objects.create(
        dataset=dataset,
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )

    add_tool = falcon_registry.get("add_dataset_rows")
    assert add_tool is not None

    entered_commit = threading.Event()
    release_commit = threading.Event()
    orig_bulk_create = Row.objects.bulk_create

    def gated_bulk_create(*args, **kwargs):
        if not entered_commit.is_set():
            entered_commit.set()
            release_commit.wait(timeout=10)
        return orig_bulk_create(*args, **kwargs)

    agent = AgentLoop(
        tool_context=ToolContext(
            user=user, organization=user.organization, workspace=workspace
        ),
        conversation=MagicMock(context_summary=""),
    )
    agent.BUILTIN_TOOL_TIMEOUT_SECONDS = 0.15

    args = {
        "dataset_id": str(dataset.id),
        "rows": [{"cells": [{"column_name": "input", "value": "hello"}]}],
    }

    async def scenario():
        with (
            patch(
                "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
                return_value=MagicMock(status="created"),
            ),
            patch.object(Row.objects, "bulk_create", side_effect=gated_bulk_create),
        ):
            try:
                content1, is_err1, _ = await agent._dispatch_builtin_tool(
                    add_tool, "add_dataset_rows", args
                )
                assert is_err1 is True
                assert "outcome is unknown" in content1.lower()
                match = re.search(r"operation_id='([^']+)'", content1)
                assert match is not None
                op_id = match.group(1)

                # Restore a generous deadline for non-timeout calls and wait
                # deterministically for the in-flight DB write to finish committing.
                agent.BUILTIN_TOOL_TIMEOUT_SECONDS = 10.0
                pending = agent._pending_dataset_appends.get(op_id)
                assert pending is not None
                release_commit.set()
                await asyncio.wait_for(asyncio.shield(pending["task"]), timeout=10.0)
                # The write must have gone through the gate, or the timeout above
                # only depended on how fast the machine is.
                assert entered_commit.is_set()

                # Retry the same logical append with the returned operation_id
                retry_args = {**args, "operation_id": op_id}
                content2, is_err2, _ = await agent._dispatch_builtin_tool(
                    add_tool, "add_dataset_rows", retry_args
                )
                assert is_err2 is False

                # Even a second direct retry with the same operation_id stays idempotent
                content3, is_err3, _ = await agent._dispatch_builtin_tool(
                    add_tool, "add_dataset_rows", retry_args
                )
                assert is_err3 is False

                # A distinct logical append (no operation_id) with identical cell value
                # MUST still create a second row.
                _, is_err4, _ = await agent._dispatch_builtin_tool(
                    add_tool, "add_dataset_rows", args
                )
                assert is_err4 is False
            finally:
                release_commit.set()

    asyncio.run(scenario())

    saved = list(
        Cell.objects.filter(dataset=dataset)
        .order_by("row__order")
        .values_list("value", flat=True)
    )
    assert saved == ["hello", "hello"]


# ── Multi-turn conversation attachment reuse with access recheck ────────────


@pytest.mark.django_db(transaction=True)
def test_followup_turn_reuses_authorized_conversation_attachment_content(
    user, workspace
):
    from accounts.models import Organization, Workspace

    conv = Conversation.objects.create(
        organization=user.organization,
        workspace=workspace,
        user=user,
        title="CSV chat",
    )
    marker = f"ROW2_MARKER_{uuid.uuid4().hex[:8]}"
    csv_file = FalconFile.objects.create(
        organization=user.organization,
        workspace=workspace,
        user=user,
        name="notes.csv",
        size=64,
        content_type="text/csv",
        storage_key="uploads/notes.csv",
        text_content=f"row,value\n1,alpha\n2,{marker}\n",
        conversation=conv,
    )
    other_org = Organization.objects.create(name="Other Org")
    other_ws = Workspace.objects.create(name="Other WS", organization=other_org)
    foreign_file = FalconFile.objects.create(
        organization=other_org,
        workspace=other_ws,
        user=user,
        name="foreign.csv",
        size=32,
        content_type="text/csv",
        storage_key="uploads/foreign.csv",
        text_content="row,value\n1,SECRET_FOREIGN\n",
    )

    # Turn 1 persisted user message with attachment metadata + stubbed reply mentioning only row 1
    Message.objects.create(
        conversation=conv,
        role="user",
        content="Report only the first row.",
        files=[
            {"id": str(csv_file.id), "name": "notes.csv"},
            {"id": str(foreign_file.id), "name": "foreign.csv"},
        ],
    )
    Message.objects.create(
        conversation=conv,
        role="assistant",
        content="Row 1 says alpha.",
    )

    consumer = FalconAIConsumer()
    consumer.user = user
    consumer.organization = user.organization
    consumer.organization_id = user.organization.id
    consumer.workspace = workspace
    consumer.workspace_id = workspace.id
    consumer._has_live_chat_access = lambda ws: ws == workspace

    async def run_followup():
        prior_ids = await consumer._load_conversation_prior_file_ids(
            str(conv.id), exclude_ids=[]
        )
        assert str(csv_file.id) in prior_ids
        loaded = await consumer._load_file_contents(
            prior_ids, include_images=False, prior=True
        )
        return loaded["text"]

    prior_context = asyncio.run(run_followup())
    assert marker in prior_context
    assert "SECRET_FOREIGN" not in prior_context

    # Recheck: if workspace access is revoked before follow-up, file content is excluded
    with patch.object(user, "can_access_workspace", return_value=False):
        revoked_context = asyncio.run(run_followup())
    assert marker not in revoked_context

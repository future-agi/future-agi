"""
Test that variable_names from WS message persist to prompt execution.

The WS consumer's execute_template_async method must extract variable_names
from the content and persist them to the execution before calling
run_template_async — mirroring the REST path behaviour.
"""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from channels.db import database_sync_to_async


@pytest.mark.django_db(transaction=True)
class TestWSVariableNamesPersistence:
    """Tests that variable_names sent over WS are persisted to execution."""

    async def test_busy_version_refused_before_ack_or_input_save(self, monkeypatch):
        from model_hub.utils.prompt_run_lease import prompt_run_lease
        from sockets.prompt_stream_consumer import PromptStreamConsumer

        org, template, execution = await self._create_minimal_data()
        consumer = PromptStreamConsumer()
        consumer.session_uuid = "session"
        consumer.send_json = AsyncMock()
        consumer._resolve_workspace_and_org = AsyncMock(
            return_value=(MagicMock(), org.id)
        )
        consumer._fetch_template_for_run = AsyncMock(return_value=template)
        consumer._make_ws_manager = MagicMock()
        runner = AsyncMock()
        monkeypatch.setattr("sockets.prompt_stream_consumer.run_template_async", runner)
        frame = {
            "template_id": str(template.id).upper(),
            "version": execution.template_version,
            "is_run": "prompt",
            "variable_names": {"name": ["new"]},
        }
        lease = prompt_run_lease(template.id, frame["version"])
        busy = await sync_to_async(lease.acquire)()
        assert busy is not None
        try:
            await consumer.handle_run_template(frame)
            await asyncio.gather(*consumer._tasks)
            consumer.send_json.assert_awaited_once()
            refusal = consumer.send_json.await_args.args[0]
            assert refusal["type"] == "error"
            assert refusal["code"] == "PROMPT_RUN_IN_PROGRESS"
            await database_sync_to_async(execution.refresh_from_db)()
            assert execution.variable_names == {}
            runner.assert_not_awaited()
        finally:
            await sync_to_async(busy.release)()

    async def test_socket_heartbeat_keeps_client_handoff_busy(
        self, monkeypatch, settings
    ):
        from django.core.cache.backends import base, locmem

        from model_hub.utils import prompt_run_lease as leases
        from sockets.prompt_stream_consumer import PromptStreamConsumer

        org, template, execution = await self._create_minimal_data()
        consumer = PromptStreamConsumer()
        consumer.user = MagicMock(id=123)
        consumer.send_json = AsyncMock()
        consumer._resolve_workspace_and_org = AsyncMock(
            return_value=(MagicMock(), org.id)
        )
        consumer._fetch_template_for_run = AsyncMock(return_value=template)
        consumer._make_ws_manager = MagicMock()
        run_id = uuid.uuid4()
        version = execution.template_version
        candidate = leases.prompt_run_lease(
            template.id, version, client_run_id=run_id, user_id=consumer.user.id
        )
        # Only move cache time. asyncio deadlines and database time stay real.
        settings.CACHES = {
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
        }
        clock = MagicMock()
        clock.time.return_value = 0
        monkeypatch.setattr(base, "time", clock)
        monkeypatch.setattr(locmem, "time", clock)
        tick = asyncio.Event()
        loop = asyncio.get_running_loop()
        original_tick = leases.PromptRunLease.heartbeat_tick

        def observed_tick(lease):
            near_expiry = clock.time.return_value == leases.LEASE_SECONDS - 1
            original_tick(lease)
            if near_expiry:
                loop.call_soon_threadsafe(tick.set)

        async def provider(**kwargs):
            clock.time.return_value = leases.LEASE_SECONDS - 1
            await asyncio.wait_for(tick.wait(), timeout=5)
            clock.time.return_value = leases.LEASE_SECONDS + 1
            assert await sync_to_async(candidate.acquire)() is None

        monkeypatch.setattr(leases, "HEARTBEAT_SECONDS", 0.01)
        monkeypatch.setattr(leases.PromptRunLease, "heartbeat_tick", observed_tick)
        monkeypatch.setattr(
            "sockets.prompt_stream_consumer.run_template_async", provider
        )
        await consumer.execute_template_async(
            {"version": version, "client_run_id": str(run_id)}, str(template.id)
        )
        consumer.send_json.assert_awaited_once()
        acknowledgement = consumer.send_json.await_args.args[0]
        assert acknowledgement["type"] == "execution_started"
        assert candidate.handoff_id == acknowledgement["attempt_id"]
        successor = await sync_to_async(candidate.acquire)()
        assert successor is candidate
        await sync_to_async(successor.release)()

    async def _create_minimal_data(self):
        """Create minimal test data without requiring user auth setup."""
        from accounts.models import Organization
        from model_hub.models.run_prompt import PromptTemplate, PromptVersion

        org = await database_sync_to_async(Organization.objects.create)(
            name="test-org-th6410"
        )
        template = await database_sync_to_async(PromptTemplate.objects.create)(
            name="test-template-th6410",
            organization=org,
        )
        execution = await database_sync_to_async(PromptVersion.objects.create)(
            original_template=template,
            template_version="1.0",
            variable_names={},
            prompt_config_snapshot={"configuration": {"output_format": "string"}},
        )
        return org, template, execution

    @patch("sockets.prompt_stream_consumer.run_template_async")
    @patch(
        "sockets.prompt_stream_consumer.PromptStreamConsumer._resolve_workspace_and_org"
    )
    @patch(
        "sockets.prompt_stream_consumer.PromptStreamConsumer._fetch_template_for_run"
    )
    async def test_variable_names_persisted_from_ws_content(
        self, mock_fetch_template, mock_resolve, mock_run_template
    ):
        """
        When execute_template_async receives content with variable_names,
        it should save them to execution.variable_names before calling
        run_template_async.
        """
        from model_hub.models.run_prompt import PromptVersion

        org, template, execution = await self._create_minimal_data()

        mock_fetch_template.return_value = template
        workspace = MagicMock()
        workspace.id = None
        mock_resolve.return_value = (workspace, org.id)

        from sockets.prompt_stream_consumer import PromptStreamConsumer

        consumer = PromptStreamConsumer.__new__(PromptStreamConsumer)
        consumer.organization_id = str(org.id)
        consumer.session_uuid = "test-session-uuid"
        consumer.channel_name = "test-channel"
        consumer.channel_layer = None
        consumer.send_json = AsyncMock()

        ws_variable_names = {
            "name": ["Alice", "Bob"],
            "product": ["Phone"],
        }

        content = {
            "template_id": str(template.id),
            "version": "1.0",
            "variable_names": ws_variable_names,
            "is_run": "prompt",
            "run_index": None,
        }

        await consumer.execute_template_async(content, str(template.id))

        # Verify execution.variable_names was updated in DB
        execution_refreshed = await database_sync_to_async(PromptVersion.objects.get)(
            id=execution.id
        )
        assert execution_refreshed.variable_names == ws_variable_names, (
            f"Expected variable_names={ws_variable_names}, "
            f"got {execution_refreshed.variable_names}"
        )

    @patch("sockets.prompt_stream_consumer.run_template_async")
    @patch(
        "sockets.prompt_stream_consumer.PromptStreamConsumer._resolve_workspace_and_org"
    )
    @patch(
        "sockets.prompt_stream_consumer.PromptStreamConsumer._fetch_template_for_run"
    )
    async def test_no_variable_names_does_not_overwrite(
        self, mock_fetch_template, mock_resolve, mock_run_template
    ):
        """
        When content has no variable_names key, execution.variable_names
        should not be overwritten (keeps its existing DB value).
        """
        from model_hub.models.run_prompt import PromptVersion

        org, template, execution = await self._create_minimal_data()

        existing_vars = {"existing_key": ["existing_val"]}
        execution.variable_names = existing_vars
        await database_sync_to_async(execution.save)()

        mock_fetch_template.return_value = template
        workspace = MagicMock()
        workspace.id = None
        mock_resolve.return_value = (workspace, org.id)

        from sockets.prompt_stream_consumer import PromptStreamConsumer

        consumer = PromptStreamConsumer.__new__(PromptStreamConsumer)
        consumer.organization_id = str(org.id)
        consumer.session_uuid = "test-session-uuid"
        consumer.channel_name = "test-channel"
        consumer.channel_layer = None
        consumer.send_json = AsyncMock()

        content = {
            "template_id": str(template.id),
            "version": "1.0",
            "is_run": "prompt",
            "run_index": None,
        }

        await consumer.execute_template_async(content, str(template.id))

        execution_refreshed = await database_sync_to_async(PromptVersion.objects.get)(
            id=execution.id
        )
        assert execution_refreshed.variable_names == existing_vars

    @patch("sockets.prompt_stream_consumer.run_template_async")
    @patch(
        "sockets.prompt_stream_consumer.PromptStreamConsumer._resolve_workspace_and_org"
    )
    @patch(
        "sockets.prompt_stream_consumer.PromptStreamConsumer._fetch_template_for_run"
    )
    async def test_empty_variable_names_does_not_overwrite(
        self, mock_fetch_template, mock_resolve, mock_run_template
    ):
        """
        When content has empty variable_names dict, it should not overwrite
        the existing DB value.
        """
        from model_hub.models.run_prompt import PromptVersion

        org, template, execution = await self._create_minimal_data()

        existing_vars = {"name": ["Alice"]}
        execution.variable_names = existing_vars
        await database_sync_to_async(execution.save)()

        mock_fetch_template.return_value = template
        workspace = MagicMock()
        workspace.id = None
        mock_resolve.return_value = (workspace, org.id)

        from sockets.prompt_stream_consumer import PromptStreamConsumer

        consumer = PromptStreamConsumer.__new__(PromptStreamConsumer)
        consumer.organization_id = str(org.id)
        consumer.session_uuid = "test-session-uuid"
        consumer.channel_name = "test-channel"
        consumer.channel_layer = None
        consumer.send_json = AsyncMock()

        content = {
            "template_id": str(template.id),
            "version": "1.0",
            "variable_names": {},
            "is_run": "prompt",
            "run_index": None,
        }

        await consumer.execute_template_async(content, str(template.id))

        execution_refreshed = await database_sync_to_async(PromptVersion.objects.get)(
            id=execution.id
        )
        assert execution_refreshed.variable_names == existing_vars

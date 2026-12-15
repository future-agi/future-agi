"""
Test that variable_names from WS message persist to prompt execution.

The WS consumer's execute_template_async method must extract variable_names
from the content and persist them to the execution before calling
run_template_async — mirroring the REST path behaviour.
"""

from unittest.mock import MagicMock, patch

import pytest
from channels.db import database_sync_to_async


@pytest.mark.django_db(transaction=True)
class TestWSVariableNamesPersistence:
    """Tests that variable_names sent over WS are persisted to execution."""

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
    async def test_ws_run_saves_variable_names_without_restoring_old_default(
        self, mock_fetch_template, mock_resolve, mock_run_template
    ):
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
        consumer.send_json = MagicMock()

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

        execution.is_default = True
        await database_sync_to_async(execution.save)(update_fields=["is_default"])
        selected = await database_sync_to_async(PromptVersion.objects.create)(
            original_template=template, template_version="2.0"
        )
        get_version = PromptVersion.objects.get

        def load_then_select(*args, **lookup):
            loaded = get_version(*args, **lookup)
            if args or lookup != {
                "original_template": template,
                "template_version": content["version"],
            }:
                return loaded
            assert loaded.pk == execution.pk and loaded.is_default
            selected.is_default = True
            selected.save(update_fields=["is_default"])
            return loaded

        with patch.object(PromptVersion.objects, "get", load_then_select):
            await consumer.execute_template_async(content, str(template.id))

        mock_run_template.assert_awaited_once()
        await database_sync_to_async(execution.refresh_from_db)()
        assert execution.variable_names == ws_variable_names
        defaults = PromptVersion.objects.filter(
            original_template=template, is_default=True
        ).values_list("pk", flat=True)
        assert await database_sync_to_async(list)(defaults) == [selected.pk]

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
        consumer.send_json = MagicMock()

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
        consumer.send_json = MagicMock()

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

"""Support-session guards for Slack install and generated write tools."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from accounts.permissions import RefusesSupportSession
from ai_tools.registry import registry
from ai_tools.tests.conftest import run_tool
from mcp_server.api_executor import DjangoAPIExecutor
from model_hub.models.develop_dataset import Dataset

pytestmark = pytest.mark.django_db


def _call(tool_name, params, context, entry):
    if entry == "run":
        return run_tool(tool_name, params, context)
    tool = registry.get(tool_name)
    assert tool is not None
    if tool.input_model is not None and hasattr(tool, "generated"):
        return tool.execute(params, context)
    return tool.execute(tool.input_model(**params), context)


class TestStartSlackAlertInstallSupportSession:
    @pytest.mark.parametrize("entry", ["run", "execute"])
    @pytest.mark.parametrize("support_flag", [True, None])
    def test_refuses_support_and_unset_sessions(
        self, tool_context, entry, support_flag
    ):
        context = replace(tool_context, support_session=support_flag)

        result = _call("start_slack_alert_install", {}, context, entry)

        assert result.is_error, result.content
        assert result.error_code == "PERMISSION_DENIED"
        assert result.content == RefusesSupportSession.message
        assert "integrations_url" not in (result.data or {})

    @pytest.mark.parametrize("entry", ["run", "execute"])
    def test_allows_users_own_sign_in(self, tool_context, settings, entry):
        settings.APP_BASE_URL = "https://app.example.test"

        result = _call("start_slack_alert_install", {}, tool_context, entry)

        assert not result.is_error, result.content
        assert (
            result.data["integrations_url"]
            == "https://app.example.test/dashboard/settings/integrations"
        )


class TestGeneratedToolSupportSession:
    @pytest.mark.parametrize("entry", ["run", "execute"])
    def test_support_session_is_refused_for_generated_write_tool(
        self, tool_context, entry
    ):
        support = replace(tool_context, support_session=True)
        params = {"new_dataset_name": "support-must-not-create"}

        with patch.object(DjangoAPIExecutor, "execute_sync") as mock_execute:
            result = _call("create_dataset", params, support, entry)

        assert result.is_error, result.content
        assert result.error_code == "PERMISSION_DENIED"
        assert result.content == RefusesSupportSession.message
        assert result.data == {"code": "support_session"}
        mock_execute.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="support-must-not-create"
        ).exists()

    def test_support_session_still_runs_read_only_generated_tool(self, tool_context):
        support = replace(tool_context, support_session=True)

        result = run_tool("whoami", {}, support)

        assert not result.is_error, result.content
        assert tool_context.user.email in result.content

    def test_users_own_sign_in_still_runs_generated_write_tool(self, tool_context):
        result = run_tool(
            "create_dataset",
            {"new_dataset_name": "own-sign-in-dataset"},
            tool_context,
        )

        assert not result.is_error, result.content
        assert Dataset.no_workspace_objects.filter(
            name="own-sign-in-dataset", workspace=tool_context.workspace
        ).exists()

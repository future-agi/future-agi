"""MCP internal transport and API executor refuse writes from support sessions."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from mcp_server.models.session import MCPSession
from mcp_server.models.usage import MCPUsageRecord
from model_hub.models.develop_dataset import Dataset
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]


def _support_client(user, workspace) -> SignedInClient:
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


class TestMCPExecutorSupportSession:
    def test_executor_refuses_write_tool_for_support_session_before_resolve(
        self, user, workspace
    ):
        context = MCPRequestContext(
            user=user,
            organization=user.organization,
            workspace=workspace,
            support_session=True,
        )

        with (
            patch("mcp_server.api_executor.resolve") as mock_resolve,
            pytest.raises(APIExecutionError) as exc_info,
        ):
            executor.execute_sync(
                registry.get("create_dataset"),
                {"new_dataset_name": "executor-support-denied"},
                context,
            )

        assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
        assert str(exc_info.value) == RefusesSupportSession.message
        assert exc_info.value.data["code"] == "support_session"
        mock_resolve.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="executor-support-denied"
        ).exists()

    def test_executor_allows_read_only_tool_for_support_session(self, user, workspace):
        context = MCPRequestContext(
            user=user,
            organization=user.organization,
            workspace=workspace,
            support_session=True,
        )

        result = executor.execute_sync(registry.get("whoami"), {}, context)

        assert str(result["id"]) == str(user.id)


class TestMCPTransportSupportSession:
    def test_transport_refuses_write_tool_for_support_session(self, user, workspace):
        body = {
            "tool_name": "create_dataset",
            "params": {"new_dataset_name": "transport-support-denied"},
        }

        with patch.object(executor, "execute_sync") as mock_execute:
            refused = _support_client(user, workspace).post(
                "/mcp/internal/tool-call/", body, format="json"
            )

        assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
        payload = refused.json()
        assert payload["code"] == "support_session"
        assert payload["detail"] == RefusesSupportSession.message
        mock_execute.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="transport-support-denied"
        ).exists()
        assert not MCPSession.objects.exists()
        assert not MCPUsageRecord.objects.exists()

    def test_transport_allows_read_only_tool_for_support_session(self, user, workspace):
        response = _support_client(user, workspace).post(
            "/mcp/internal/tool-call/",
            {"tool_name": "whoami", "params": {}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert user.email in response.json()["result"]["content"]

    def test_transport_allows_write_tool_for_users_own_sign_in(self, user, workspace):
        response = sign_in(user, workspace=workspace).post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "create_dataset",
                "params": {"new_dataset_name": "transport-own-sign-in"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert Dataset.no_workspace_objects.filter(
            name="transport-own-sign-in", workspace=workspace
        ).exists()

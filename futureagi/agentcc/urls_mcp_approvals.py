"""MCP approval routes, included ahead of the agentcc router."""

from django.urls import path

from agentcc.views.mcp_approvals import MCPApprovalDecisionView, MCPApprovalListView

urlpatterns = [
    path(
        "mcp/approvals/",
        MCPApprovalListView.as_view(),
        name="agentcc-mcp-approvals",
    ),
    path(
        "mcp/approvals/<str:approval_id>/decision/",
        MCPApprovalDecisionView.as_view(),
        name="agentcc-mcp-approval-decision",
    ),
]

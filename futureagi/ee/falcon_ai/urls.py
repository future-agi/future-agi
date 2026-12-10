from django.urls import path

from ee.falcon_ai.views import (
    ConversationDetailView,
    ConversationListView,
    FileUploadView,
    MessageFeedbackView,
    StreamStatusView,
)
from ee.falcon_ai.views_connectors import (
    MCPConnectorApproveView,
    MCPConnectorAuthenticateView,
    MCPConnectorDetailView,
    MCPConnectorDiscoverView,
    MCPConnectorListView,
    MCPConnectorOAuthCallbackView,
    MCPConnectorReviewListView,
    MCPConnectorTestView,
    MCPConnectorToolsView,
)
from ee.falcon_ai.views_memory import (
    MemoryApproveAllView,
    MemoryApproveView,
    MemoryDeleteView,
    MemoryListView,
    MemoryReviewListView,
)
from ee.falcon_ai.views_quick_analysis import QuickAnalysisView
from ee.falcon_ai.views_skills import SkillDetailView, SkillListView

urlpatterns = [
    # Conversations
    path("conversations/", ConversationListView.as_view(), name="falcon-conversations"),
    path(
        "conversations/<uuid:conversation_id>/",
        ConversationDetailView.as_view(),
        name="falcon-conversation-detail",
    ),
    path(
        "conversations/<uuid:conversation_id>/stream-status/",
        StreamStatusView.as_view(),
        name="falcon-stream-status",
    ),
    path(
        "messages/<uuid:message_id>/feedback/",
        MessageFeedbackView.as_view(),
        name="falcon-message-feedback",
    ),
    # File upload
    path("files/upload/", FileUploadView.as_view(), name="falcon-file-upload"),
    # Skills
    path("skills/", SkillListView.as_view(), name="falcon-skills"),
    path(
        "skills/<uuid:skill_id>/",
        SkillDetailView.as_view(),
        name="falcon-skill-detail",
    ),
    # Memory
    path("memory/", MemoryListView.as_view(), name="falcon-memory"),
    path(
        "memory/review/",
        MemoryReviewListView.as_view(),
        name="falcon-memory-review",
    ),
    path(
        "memory/approve-all/",
        MemoryApproveAllView.as_view(),
        name="falcon-memory-approve-all",
    ),
    path(
        "memory/<uuid:memory_id>/",
        MemoryDeleteView.as_view(),
        name="falcon-memory-delete",
    ),
    path(
        "memory/<uuid:memory_id>/approve/",
        MemoryApproveView.as_view(),
        name="falcon-memory-approve",
    ),
    # MCP Connectors
    path(
        "mcp-connectors/", MCPConnectorListView.as_view(), name="falcon-mcp-connectors"
    ),
    path(
        "mcp-connectors/review/",
        MCPConnectorReviewListView.as_view(),
        name="falcon-mcp-connector-review",
    ),
    path(
        "mcp-connectors/<uuid:connector_id>/",
        MCPConnectorDetailView.as_view(),
        name="falcon-mcp-connector-detail",
    ),
    path(
        "mcp-connectors/<uuid:connector_id>/discover/",
        MCPConnectorDiscoverView.as_view(),
        name="falcon-mcp-connector-discover",
    ),
    path(
        "mcp-connectors/<uuid:connector_id>/test/",
        MCPConnectorTestView.as_view(),
        name="falcon-mcp-connector-test",
    ),
    path(
        "mcp-connectors/<uuid:connector_id>/tools/",
        MCPConnectorToolsView.as_view(),
        name="falcon-mcp-connector-tools",
    ),
    path(
        "mcp-connectors/<uuid:connector_id>/authenticate/",
        MCPConnectorAuthenticateView.as_view(),
        name="falcon-mcp-connector-authenticate",
    ),
    path(
        "mcp-connectors/<uuid:connector_id>/approve/",
        MCPConnectorApproveView.as_view(),
        name="falcon-mcp-connector-approve",
    ),
    path(
        "mcp-connectors/<uuid:connector_id>/oauth/callback/",
        MCPConnectorOAuthCallbackView.as_view(),
        name="falcon-mcp-connector-oauth-callback",
    ),
    # Quick analysis (single-shot LLM for Imagine dynamic widgets)
    path("quick-analysis/", QuickAnalysisView.as_view(), name="falcon-quick-analysis"),
]

from rest_framework import serializers

from agentcc.services.credential_manager import ENCRYPTED_PREFIX
from ee.falcon_ai.models import MCPConnector
from tracer.serializers.filters import StrictInputSerializer

# Fixed text: the refused value is never echoed back.
STORED_FORM_REFUSED = "The header value is not in a form that can be accepted."


def is_stored_form(value) -> bool:
    """True for a value that starts with the stored-ciphertext prefix."""
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


class MCPConnectorListSerializer(serializers.ModelSerializer):
    tool_count = serializers.SerializerMethodField()

    class Meta:
        model = MCPConnector
        fields = [
            "id",
            "name",
            "server_url",
            "transport",
            "auth_type",
            "is_active",
            "is_verified",
            "tool_count",
            "last_discovery_at",
            "last_error",
            "created_at",
        ]

    def get_tool_count(self, obj):
        return len(obj.enabled_tool_names or [])


class MCPConnectorDetailSerializer(serializers.ModelSerializer):
    # Hash of the model-visible content shown here (name, server, transport,
    # auth header name, tools and their selection); approving the connector
    # needs the same value, so an approval covers only what the approver saw
    # (ee.falcon_ai.mcp_tools.connector_content_hash).
    version = serializers.SerializerMethodField()
    # True until an active Admin or Owner approves the content as it is now
    # (ee.falcon_ai.mcp_tools.connector_is_trusted).
    needs_admin_review = serializers.SerializerMethodField()

    class Meta:
        model = MCPConnector
        fields = [
            "id",
            "name",
            "server_url",
            "transport",
            "auth_type",
            "auth_header_name",
            "is_active",
            "is_verified",
            "discovered_tools",
            "enabled_tool_names",
            "last_discovery_at",
            "last_error",
            "created_at",
            "updated_at",
            "needs_admin_review",
            "version",
        ]
        read_only_fields = ["needs_admin_review", "version"]

    def get_version(self, obj) -> str:
        from ee.falcon_ai.mcp_tools import connector_content_hash

        return connector_content_hash(obj)

    def get_needs_admin_review(self, obj) -> bool:
        from ee.falcon_ai.mcp_tools import connector_is_trusted

        return not connector_is_trusted(obj)


class MCPConnectorReviewListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    results = MCPConnectorDetailSerializer(many=True)


class MCPConnectorApproveSerializer(StrictInputSerializer):
    # The ``version`` (content hash) of the connector as the approver saw it.
    version = serializers.CharField(max_length=64)


class MCPConnectorCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    server_url = serializers.URLField()
    transport = serializers.ChoiceField(
        choices=["sse", "streamable_http"], default="streamable_http"
    )
    auth_type = serializers.ChoiceField(
        choices=["none", "api_key", "bearer", "oauth"], default="none"
    )
    auth_header_name = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default="Authorization"
    )
    auth_header_value = serializers.CharField(
        required=False, allow_blank=True, default=""
    )

    def validate_server_url(self, value):
        from ee.falcon_ai.outbound import check_connector_url

        try:
            check_connector_url(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from None
        return value

    def validate_auth_header_value(self, value):
        if is_stored_form(value):
            raise serializers.ValidationError(STORED_FORM_REFUSED)
        return value

    def validate_auth_header_name(self, value):
        from ee.falcon_ai.outbound import HEADER_NOT_ALLOWED, header_name_allowed

        if value and not header_name_allowed(value):
            raise serializers.ValidationError(HEADER_NOT_ALLOWED)
        return value


class MCPConnectorToolsSerializer(serializers.Serializer):
    enabled_tool_names = serializers.ListField(child=serializers.CharField())

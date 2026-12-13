from rest_framework import serializers

from agentcc.services.org_config_secrets import mask_url
from ee.falcon_ai.models import MCPConnector


class _MCPConnectorSerializerBase(serializers.ModelSerializer):
    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "server_url" in data:
            data["server_url"] = mask_url(data["server_url"])
        return data


class MCPConnectorListSerializer(_MCPConnectorSerializerBase):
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


class MCPConnectorDetailSerializer(_MCPConnectorSerializerBase):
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
        ]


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

    def validate_auth_header_name(self, value):
        from ee.falcon_ai.outbound import HEADER_NOT_ALLOWED, header_name_allowed

        if value and not header_name_allowed(value):
            raise serializers.ValidationError(HEADER_NOT_ALLOWED)
        return value


class MCPConnectorToolsSerializer(serializers.Serializer):
    enabled_tool_names = serializers.ListField(child=serializers.CharField())

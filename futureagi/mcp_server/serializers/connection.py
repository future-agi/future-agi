from rest_framework import serializers

from mcp_server.models.connection import MCPConnection
from mcp_server.serializers.tool_config import MCPToolGroupConfigSerializer


class MCPConnectionSerializer(serializers.ModelSerializer):
    tool_config = MCPToolGroupConfigSerializer(read_only=True)

    class Meta:
        model = MCPConnection
        fields = [
            "id",
            "connection_mode",
            "is_active",
            "reconnect_required",
            "client_name",
            "client_version",
            "created_at",
            "updated_at",
            "tool_config",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "tool_config",
            "reconnect_required",
        ]


class MCPConnectionUpdateSerializer(serializers.ModelSerializer):
    def update(self, instance, validated_data):
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save(update_fields=[*validated_data, "updated_at"])
        return instance

    class Meta:
        model = MCPConnection
        fields = ["connection_mode", "is_active"]

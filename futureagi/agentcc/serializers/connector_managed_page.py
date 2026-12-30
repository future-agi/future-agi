"""DRF serializers for the Dedicated Managed MCP Page API."""

from __future__ import annotations

from rest_framework import serializers


class ConnectorManagedAppIconSerializer(serializers.Serializer):
    """Inline SVG icon metadata when provided by the connector catalog."""

    light = serializers.CharField(required=False, allow_blank=True)
    dark = serializers.CharField(required=False, allow_blank=True)
    color = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class ConnectorManagedAppSerializer(serializers.Serializer):
    """App identity metadata rendered on the dedicated Managed MCP page."""

    id = serializers.CharField()
    name = serializers.CharField()
    vendor = serializers.CharField(allow_blank=True)
    icon_url = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    icon = ConnectorManagedAppIconSerializer(required=False, allow_null=True)


class ConnectorManagedEndpointSerializer(serializers.Serializer):
    """Dedicated per-app virtual server MCP endpoint metadata."""

    url = serializers.CharField()
    slug = serializers.CharField()
    virtual_server_id = serializers.CharField(allow_blank=True)
    client_oauth_enabled = serializers.BooleanField()


class ConnectorManagedConnectionSerializer(serializers.Serializer):
    """Live account and connection status without any secret material."""

    state = serializers.ChoiceField(
        choices=["connected", "needs_sign_in", "not_synced", "disabled"]
    )
    scope = serializers.ChoiceField(choices=["personal", "workspace"])
    account_label = serializers.CharField(allow_null=True, required=False)
    connected_at = serializers.CharField(allow_null=True, required=False)
    can_reconnect = serializers.BooleanField()
    can_disconnect = serializers.BooleanField()


class ConnectorManagedToolSerializer(serializers.Serializer):
    """Single connector tool with effective access read from the saved virtual server."""

    name = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    access = serializers.ChoiceField(choices=["allow", "ask", "deny"])


class ConnectorManagedPageResultSerializer(serializers.Serializer):
    """Payload for ``GET /agentcc/connectors/apps/<app_id>/managed/``."""

    app = ConnectorManagedAppSerializer()
    posture = serializers.ChoiceField(
        choices=[
            "platform_key",
            "platform_oauth",
            "dcr",
            "no_auth",
            "org_oauth",
            "api_key",
        ]
    )
    server_id = serializers.CharField()
    provider_id = serializers.CharField(allow_blank=True)
    endpoint = ConnectorManagedEndpointSerializer()
    connection = ConnectorManagedConnectionSerializer()
    requested_scopes = serializers.ListField(child=serializers.CharField())
    tools = ConnectorManagedToolSerializer(many=True)
    gateway_synced = serializers.BooleanField()


class ConnectorManagedPageResponseSerializer(serializers.Serializer):
    """Standard Future AGI envelope wrapping ``ConnectorManagedPageResultSerializer``."""

    status = serializers.BooleanField()
    result = ConnectorManagedPageResultSerializer()

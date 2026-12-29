"""DRF serializers for 1-click Connector Quick-Connect."""

from __future__ import annotations

from rest_framework import serializers


class ConnectorQuickConnectRequestSerializer(serializers.Serializer):
    """Request body for ``POST /agentcc/connectors/apps/<app_id>/quick-connect/``."""

    provider_id = serializers.CharField(
        max_length=64, required=False, allow_blank=True, allow_null=True
    )
    scope = serializers.ChoiceField(
        choices=["personal", "workspace"], required=False, allow_null=True
    )
    url_variables = serializers.DictField(
        child=serializers.CharField(max_length=253), required=False, default=dict
    )
    return_to = serializers.CharField(
        max_length=512, required=False, allow_blank=True, allow_null=True
    )


class ConnectorQuickConnectFieldSerializer(serializers.Serializer):
    """Structured field descriptor returned when additional user input is needed."""

    name = serializers.CharField()  # type: ignore[assignment]
    label = serializers.CharField()  # type: ignore[assignment]
    type = serializers.ChoiceField(choices=["secret", "text"])
    required = serializers.BooleanField()  # type: ignore[assignment]
    help = serializers.CharField(required=False, allow_blank=True, default="")
    help_url = serializers.CharField(required=False, allow_blank=True, default="")
    default = serializers.CharField(required=False, allow_blank=True, default="")
    pattern = serializers.CharField(required=False, allow_blank=True, default="")


class ConnectorQuickConnectResultSerializer(serializers.Serializer):
    """Outcome payload for 1-click quick-connect (connected, redirect, or requires_input)."""

    status = serializers.ChoiceField(
        choices=["connected", "redirect", "requires_input"]
    )
    mode = serializers.ChoiceField(
        choices=[
            "instant",
            "no_auth",
            "oauth_dcr",
            "oauth_platform",
            "api_key",
            "own_oauth_app",
            "url_variables",
        ]
    )
    app_id = serializers.CharField()
    provider_id = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    server_id = serializers.CharField(required=False, allow_null=True)
    scope = serializers.ChoiceField(
        choices=["personal", "workspace"], required=False, allow_null=True
    )

    # Path 1: instant / no_auth connected
    tools_count = serializers.IntegerField(required=False)
    mcp_url = serializers.CharField(required=False, allow_blank=True)
    virtual_server_id = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    already_connected = serializers.BooleanField(required=False)

    # Path 2 & 3: OAuth redirect
    authorize_url = serializers.CharField(required=False)
    expires_in = serializers.IntegerField(required=False)

    # Shared provisioning metadata
    mcp_enabled = serializers.BooleanField(required=False)
    mcp_turned_on = serializers.BooleanField(required=False)
    gateway_synced = serializers.BooleanField(required=False)
    gateway_warning = serializers.CharField(required=False, allow_blank=True)

    # Path 4: structured fallback
    reason = serializers.CharField(required=False, allow_blank=True)
    message = serializers.CharField(required=False, allow_blank=True)
    fields = ConnectorQuickConnectFieldSerializer(many=True, required=False)  # type: ignore[assignment]
    redirect_uri = serializers.CharField(required=False, allow_blank=True)
    client_group = serializers.CharField(required=False, allow_blank=True)


class ConnectorQuickConnectResponseSerializer(serializers.Serializer):
    """Standard Future AGI envelope wrapping ``ConnectorQuickConnectResultSerializer``."""

    status = serializers.BooleanField()
    result = ConnectorQuickConnectResultSerializer()

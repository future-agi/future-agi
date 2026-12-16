"""Contracts of the console routes that read or act on the gateway's MCP
runtime: the tools it serves, the tool calls held for approval, and the
connection test for an upstream MCP URL.

Each response row has the fields the gateway's admin API sends
(``agentcc-gateway/internal/contracts/generated/gateway_admin.go``), and an
approval row also the names the console adds from the organization's own
data. The organization always comes from the session, never from the
request.
"""

from rest_framework import serializers

APPROVAL_STATUSES = ("pending", "approved", "denied", "expired", "used")
PROBE_TRANSPORTS = ("http", "sse")
PROBE_AUTH_TYPES = ("bearer", "api_key")


class _ClosedSerializer(serializers.Serializer):
    """A nested object that refuses keys it does not declare."""

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    {key: ["Unknown field."] for key in unknown}
                )
        return super().to_internal_value(data)


# --- Served tools --------------------------------------------------------


class GatewayMCPServedToolsQuerySerializer(serializers.Serializer):
    """Optional narrowing; an empty value means no narrowing."""

    vs = serializers.CharField(required=False, allow_blank=True, max_length=256)
    key_id = serializers.CharField(required=False, allow_blank=True, max_length=256)
    server_id = serializers.CharField(required=False, allow_blank=True, max_length=256)


class GatewayMCPServedToolIdentitySerializer(serializers.Serializer):
    platform = serializers.CharField()
    toolkit_slug = serializers.CharField(allow_blank=True)
    toolkit_name = serializers.CharField(allow_blank=True)
    source = serializers.CharField(required=False, allow_blank=True)  # type: ignore[assignment]


class GatewayMCPServedToolPriceSerializer(serializers.Serializer):
    sku = serializers.CharField()
    usd_per_unit_billed = serializers.FloatField()
    markup_percent = serializers.FloatField()


class GatewayMCPServedToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    server_id = serializers.CharField()
    upstream_name = serializers.CharField()
    revision = serializers.CharField(required=False, allow_blank=True)
    quarantined = serializers.BooleanField()
    identity = GatewayMCPServedToolIdentitySerializer(required=False)
    annotations = serializers.DictField(required=False)
    price = GatewayMCPServedToolPriceSerializer(required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    input_schema = serializers.DictField(required=False)
    version = serializers.CharField(required=False, allow_blank=True)
    deprecated = serializers.BooleanField(required=False)
    deprecation_message = serializers.CharField(required=False, allow_blank=True)
    replaced_by = serializers.CharField(required=False, allow_blank=True)


class GatewayMCPServedToolsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GatewayMCPServedToolSerializer(many=True)


# --- Approvals -----------------------------------------------------------


class AgentccMCPApprovalListQuerySerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=APPROVAL_STATUSES, required=False)
    cursor = serializers.CharField(required=False, max_length=4096)
    limit = serializers.IntegerField(required=False, min_value=1, max_value=1000)


class AgentccMCPApprovalPrincipalSerializer(serializers.Serializer):
    kind = serializers.CharField()
    key_id = serializers.CharField(required=False, allow_blank=True)
    user_id = serializers.CharField(required=False, allow_blank=True)
    client_id = serializers.CharField(required=False, allow_blank=True)


class AgentccMCPApprovalRequesterSerializer(serializers.Serializer):
    """Who made the held call, as this organization names them. A field is
    present only when the organization has that name."""

    key_name = serializers.CharField(
        required=False,
        help_text="Name of the organization's API key named in principal.key_id.",
    )
    key_owner = serializers.CharField(
        required=False, help_text="Owner recorded on that API key."
    )
    user_name = serializers.CharField(
        required=False,
        help_text=(
            "Name of the active organization member named in principal.user_id."
        ),
    )


class AgentccMCPApprovalSerializer(serializers.Serializer):
    approval_id = serializers.CharField()
    org_id = serializers.CharField()
    virtual_server_id = serializers.CharField(allow_blank=True)
    tool = serializers.CharField()
    args_hash = serializers.CharField(allow_blank=True)
    agent_run_id = serializers.CharField(required=False, allow_blank=True)
    principal = AgentccMCPApprovalPrincipalSerializer()
    end_user = serializers.CharField(required=False, allow_blank=True)
    status = serializers.ChoiceField(choices=APPROVAL_STATUSES)
    requested_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField()
    decided_by = serializers.CharField(required=False, allow_blank=True)
    decided_at = serializers.DateTimeField(required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True)
    requested_by = AgentccMCPApprovalRequesterSerializer()
    decided_by_name = serializers.CharField(
        allow_null=True,
        help_text=(
            "Name of the active organization member named in decided_by; null "
            "when there is no decision or the decider is not a current member."
        ),
    )


class AgentccMCPApprovalListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccMCPApprovalSerializer(many=True)
    next_cursor = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text=(
            "Pass as cursor for the next page. Empty or absent when there is "
            "no next page."
        ),
    )


class AgentccMCPApprovalDecisionRequestSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=("approve", "deny"))
    args_hash = serializers.RegexField(
        r"^[0-9a-fA-F]{64}$",
        required=False,
        help_text=(
            "SHA-256 of the arguments the reviewer was shown, as the approval "
            "row's args_hash. Required to approve."
        ),
    )

    def validate_args_hash(self, value):
        return value.lower()

    def validate(self, attrs):
        if attrs["decision"] == "approve" and not attrs.get("args_hash"):
            raise serializers.ValidationError(
                {"args_hash": ["An approve must name the args_hash it was shown."]}
            )
        return attrs


class AgentccMCPApprovalResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccMCPApprovalSerializer()


# --- Probe ---------------------------------------------------------------


class AgentccMCPProbeAuthPartSerializer(_ClosedSerializer):
    # "in" is a Python keyword, so the field is declared in __init__.
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["in"] = serializers.CharField(max_length=32)
        self.fields["name"] = serializers.CharField(max_length=256)
        self.fields["value"] = serializers.CharField(
            max_length=8192, trim_whitespace=False
        )


class AgentccMCPProbeAuthSerializer(_ClosedSerializer):
    """A credential used for this probe only; never stored or logged."""

    type = serializers.ChoiceField(choices=PROBE_AUTH_TYPES)
    header = serializers.CharField(required=False, max_length=128)
    name = serializers.CharField(required=False, max_length=256)
    value = serializers.CharField(max_length=8192, trim_whitespace=False)
    parts = AgentccMCPProbeAuthPartSerializer(many=True, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["in"] = serializers.ChoiceField(
            choices=("query",),
            required=False,
            help_text="query sends an api_key as the query parameter name.",
        )


class AgentccMCPProbeRequestSerializer(serializers.Serializer):
    url = serializers.CharField(max_length=2048)
    transport = serializers.ChoiceField(choices=PROBE_TRANSPORTS, required=False)
    auth = AgentccMCPProbeAuthSerializer(required=False)
    credential_id = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text=(
            "Not accepted: stored credentials are not available here. Send "
            "the credential inline as auth."
        ),
    )
    catalog_ref = serializers.CharField(required=False, max_length=256)
    part_values = serializers.DictField(
        child=serializers.CharField(max_length=253), required=False
    )


class AgentccMCPProbeServerInfoSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True)
    title = serializers.CharField(required=False, allow_blank=True)
    version = serializers.CharField(required=False, allow_blank=True)


class AgentccMCPProbeToolSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True)
    title = serializers.CharField(required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    read_only_hint = serializers.BooleanField(required=False)
    destructive_hint = serializers.BooleanField(required=False)
    idempotent_hint = serializers.BooleanField(required=False)
    open_world_hint = serializers.BooleanField(required=False)
    revision = serializers.CharField(required=False, allow_blank=True)


class AgentccMCPProbeResultSerializer(serializers.Serializer):
    ok = serializers.BooleanField()
    era = serializers.CharField(required=False, allow_blank=True)
    server_info = AgentccMCPProbeServerInfoSerializer(required=False)
    tool_count = serializers.IntegerField(required=False, min_value=0)
    tools_hash = serializers.CharField(required=False, allow_blank=True)
    tools = AgentccMCPProbeToolSerializer(many=True, required=False)
    latency_ms = serializers.IntegerField(min_value=0)
    error = serializers.CharField(allow_null=True)


class AgentccMCPProbeResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccMCPProbeResultSerializer()

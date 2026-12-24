from rest_framework import serializers

from tfc.utils.api_serializers import ManagementAPIErrorResponseSerializer


class MCPApprovalMessageSerializer(serializers.Serializer):
    """Message-only responses returned directly by the approval bridge."""

    message = serializers.CharField()


class MCPApprovalNotFoundSerializer(ManagementAPIErrorResponseSerializer):
    """Gateway 404s have only message; overlong IDs use the DRF error envelope."""

    message = serializers.CharField()


class MCPApprovalDecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["approve", "deny"])
    note = serializers.CharField(max_length=1024, allow_blank=True, default="")
    # The fingerprint of the arguments the person approving was shown: the
    # card's call.args_hash, which is the approval's own. Required to approve;
    # the view refuses one that is not the approval's, and refuses any call
    # whose arguments are not listed whole (call.approvable false), so a
    # request with no arguments shown cannot be approved.
    args_hash = serializers.RegexField(
        r"^[a-f0-9]{64}$", required=False, allow_blank=False
    )

    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) - {"decision", "note", "args_hash"}:
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        "Only decision, note and args_hash are accepted."
                    ]
                }
            )
        return super().to_internal_value(data)

    def validate(self, attrs):
        if attrs["decision"] == "approve" and not attrs.get("args_hash"):
            raise serializers.ValidationError(
                {
                    "args_hash": [
                        "Approving needs the fingerprint of the arguments shown."
                    ]
                }
            )
        return attrs

    def validate_note(self, value):
        if len(value.encode()) > 1024:
            raise serializers.ValidationError("The note must fit in 1024 UTF-8 bytes.")
        return value


class MCPApprovalPrincipalSerializer(serializers.Serializer):
    kind = serializers.CharField()
    key_id = serializers.CharField(required=False)
    user_id = serializers.CharField(required=False)
    client_id = serializers.CharField(required=False)


class MCPApprovalArgumentSerializer(serializers.Serializer):
    """One leaf of the arguments: its JSON path and its value as a JSON
    literal, whole, with characters that print nothing written as escapes."""

    name = serializers.CharField(allow_blank=True)
    value = serializers.CharField(allow_blank=True)
    type = serializers.ChoiceField(
        choices=["string", "number", "boolean", "null", "object", "array"]
    )
    non_ascii = serializers.BooleanField(required=False)


class MCPApprovalCallSerializer(serializers.Serializer):
    """The stored call's arguments, every leaf whole, or why there are none.

    Plain text, never HTML (services/mcp_approval_summary). With over_limit
    the arguments are too large to show: no fields, and no approving.
    approvable is the server's decision, the one the decision view enforces:
    true only for recorded arguments that hash to the approval's args_hash
    and are listed whole; false for every other reason.
    """

    recorded = serializers.BooleanField()
    reason = serializers.ChoiceField(
        choices=[
            "recorded",
            "not_recorded",
            "not_matched",
            "awaiting_record",
            "too_large",
        ]
    )
    kind = serializers.ChoiceField(choices=["fields"], required=False)
    # The fingerprint the fields were checked against: the approval's own.
    args_hash = serializers.CharField(required=False)
    fields = MCPApprovalArgumentSerializer(many=True, required=False)  # type: ignore[assignment]
    over_limit = serializers.BooleanField(required=False)
    approvable = serializers.BooleanField()
    # UTF-8 bytes of the fields' names and values together.
    size = serializers.IntegerField(required=False)
    # The tool-call row whose arguments these are.
    call_id = serializers.IntegerField(required=False)


class MCPApprovalRequesterSerializer(serializers.Serializer):
    key_name = serializers.CharField(required=False)
    key_owner = serializers.CharField(required=False)
    user_name = serializers.CharField(required=False)
    client_name = serializers.CharField(required=False)
    agent_name = serializers.CharField(required=False)


class MCPApprovalCallResultSerializer(serializers.Serializer):
    """The approved call the agent made afterwards, from its stored row."""

    call_id = serializers.IntegerField()
    outcome = serializers.CharField()
    recorded = serializers.BooleanField()
    message_id = serializers.CharField(required=False)
    summary = serializers.CharField(required=False)


class MCPApprovalSerializer(serializers.Serializer):
    approval_id = serializers.CharField(max_length=4096)
    org_id = serializers.CharField()
    virtual_server_id = serializers.CharField()
    tool = serializers.CharField()
    # Left out for another person's request, unless the reader is an Owner or
    # Admin of the organization.
    args_hash = serializers.CharField(required=False)
    agent_run_id = serializers.CharField(required=False)
    principal = MCPApprovalPrincipalSerializer()
    # Omitted when the gateway sends none (its JSON uses omitempty), so a row
    # without an end user keeps the published shape.
    end_user = serializers.CharField(required=False, read_only=True)
    status = serializers.ChoiceField(
        choices=["pending", "approved", "denied", "used", "expired"]
    )
    requested_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField()
    decided_by = serializers.CharField(required=False)
    decided_at = serializers.DateTimeField(required=False)
    note = serializers.CharField(required=False)
    decided_by_name = serializers.CharField(required=False)
    call = MCPApprovalCallSerializer(required=False)
    requested_by = MCPApprovalRequesterSerializer(required=False)
    used_call = MCPApprovalCallResultSerializer(required=False)


class MCPApprovalResultSerializer(serializers.Serializer):
    result = MCPApprovalSerializer()


class MCPApprovalListResultSerializer(serializers.Serializer):
    result = MCPApprovalSerializer(many=True)

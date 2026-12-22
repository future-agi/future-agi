from rest_framework import serializers

from agentcc.models.session import AgentccSession
from agentcc.services.session_activity import (
    IDLE,
    closed_reason,
    effective_status,
    idle_timeout_seconds,
)


class AgentccSessionSerializer(serializers.ModelSerializer):
    first_request_at = serializers.DateTimeField(read_only=True, allow_null=True)
    last_request_at = serializers.DateTimeField(read_only=True, allow_null=True)
    closed_reason = serializers.SerializerMethodField()
    idle_timeout_seconds = serializers.SerializerMethodField()

    class Meta:
        model = AgentccSession
        fields = [
            "id",
            "organization",
            "session_id",
            "name",
            "status",
            "metadata",
            "created_at",
            "updated_at",
            "first_request_at",
            "last_request_at",
            "closed_reason",
            "idle_timeout_seconds",
        ]
        read_only_fields = [
            "id",
            "organization",
            "created_at",
            "updated_at",
        ]

    def validate_status(self, value):
        valid = [c[0] for c in AgentccSession.STATUS_CHOICES]
        if value not in valid:
            raise serializers.ValidationError(
                f"status must be one of: {', '.join(valid)}"
            )
        if (
            value == AgentccSession.ACTIVE
            and self.instance is not None
            and closed_reason(self.instance) == IDLE
        ):
            raise serializers.ValidationError(
                "This session is idle. A new request with this session id opens it again."
            )
        return value

    def get_closed_reason(self, obj: AgentccSession) -> str:
        return closed_reason(obj)

    def get_idle_timeout_seconds(self, obj: AgentccSession) -> int:
        return idle_timeout_seconds()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["status"] = effective_status(instance)
        return data

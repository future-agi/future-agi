from rest_framework import serializers

from agentcc.models import AgentccRequestLog
from agentcc.models.guardrail_feedback import AgentccGuardrailFeedback
from agentcc.request_log_scope import reads_organization_request_logs


class ReadableRequestLogField(serializers.PrimaryKeyRelatedField):
    """A request log the caller can read, by id.

    The model's default manager finds only the selected workspace's logs. An
    Owner or Admin reads the organization's logs in any workspace
    (``reads_organization_request_logs``), so their ids are looked up in the
    organization; another organization's log is still reported as missing.
    """

    def get_queryset(self):
        request = self.context.get("request")
        if request is not None and reads_organization_request_logs(request):
            return AgentccRequestLog.no_workspace_objects.filter(
                organization=request.organization
            )
        return super().get_queryset()


class AgentccGuardrailFeedbackSerializer(serializers.ModelSerializer):
    request_log = ReadableRequestLogField(queryset=AgentccRequestLog.objects)

    class Meta:
        model = AgentccGuardrailFeedback
        fields = [
            "id",
            "organization",
            "request_log",
            "check_name",
            "feedback",
            "comment",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "created_by",
            "created_at",
            "updated_at",
        ]

    def validate_feedback(self, value):
        valid = [c[0] for c in AgentccGuardrailFeedback.FEEDBACK_CHOICES]
        if value not in valid:
            raise serializers.ValidationError(
                f"feedback must be one of: {', '.join(valid)}"
            )
        return value

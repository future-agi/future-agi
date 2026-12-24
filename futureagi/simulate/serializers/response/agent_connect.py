from rest_framework import serializers

from simulate.serializers.agent_reading import ENTRY_OPTION_REASONS


class AgentScanStartedResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    status = serializers.CharField(read_only=True)


class FoundAgentFrameworkSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    version = serializers.CharField(read_only=True, allow_null=True)
    label = serializers.CharField(read_only=True, allow_null=True)  # type: ignore[assignment]  # the API field is named label, as Field's own


class FoundAgentEstimatesSerializer(serializers.Serializer):
    tools = serializers.IntegerField(read_only=True, min_value=0, allow_null=True)
    prompt_files = serializers.IntegerField(read_only=True, min_value=0)
    tools_counted = serializers.BooleanField(
        read_only=True, required=False, allow_null=True
    )


class FoundAgentEntryOptionSerializer(serializers.Serializer):
    path = serializers.CharField(read_only=True)
    reason = serializers.ChoiceField(choices=ENTRY_OPTION_REASONS, read_only=True)


class FoundAgentSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    subfolder = serializers.CharField(read_only=True, allow_blank=True)
    entry = serializers.CharField(read_only=True)
    entry_options = FoundAgentEntryOptionSerializer(
        many=True, read_only=True, default=list
    )
    framework = FoundAgentFrameworkSerializer(read_only=True)
    confidence = serializers.ChoiceField(
        choices=("high", "medium", "low"), read_only=True
    )
    evidence = serializers.ListField(child=serializers.CharField(), read_only=True)
    env_names = serializers.ListField(child=serializers.CharField(), read_only=True)
    required_env_names = serializers.ListField(
        child=serializers.CharField(), read_only=True, default=list
    )
    required_env_choices = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField()),
        read_only=True,
        default=list,
    )
    estimates = FoundAgentEstimatesSerializer(read_only=True)
    instrumentation = serializers.ChoiceField(
        choices=("traceai", "opentelemetry", "none"),
        read_only=True,
        default="none",
    )
    code_project = serializers.CharField(
        read_only=True, required=False, allow_null=True
    )
    connected_agent_id = serializers.UUIDField(read_only=True, allow_null=True)


class AgentScanErrorSerializer(serializers.Serializer):
    code = serializers.CharField(read_only=True)
    message = serializers.CharField(read_only=True)


class AgentScanFailureSerializer(serializers.Serializer):
    code = serializers.CharField(read_only=True)
    message = serializers.CharField(read_only=True)
    retryable = serializers.BooleanField(read_only=True)


class AgentScanResponseSerializer(serializers.Serializer):
    """A scan as the drawer polls it: pending, running, then the agents found (or
    none), the scan's own error, or the failure that stopped it."""

    id = serializers.UUIDField(read_only=True)
    status = serializers.ChoiceField(
        choices=("pending", "running", "found", "none", "error", "failed"),
        read_only=True,
    )
    kind = serializers.CharField(read_only=True)
    repository = serializers.CharField(read_only=True, allow_null=True)
    ref = serializers.CharField(read_only=True, allow_null=True)
    commit_sha = serializers.CharField(read_only=True, allow_null=True)
    agents = FoundAgentSerializer(many=True, read_only=True)
    truncated = serializers.BooleanField(read_only=True)
    error = AgentScanErrorSerializer(read_only=True, allow_null=True)
    failure = AgentScanFailureSerializer(read_only=True, allow_null=True)


class AgentConnectResponseSerializer(serializers.Serializer):
    agent_id = serializers.UUIDField(read_only=True)
    version_id = serializers.UUIDField(read_only=True)
    exists = serializers.BooleanField(read_only=True)


class ConnectedAgentResponseSerializer(serializers.Serializer):
    """The connected agent an environment build would run on, with the names of the
    keys it holds as references; nothing when there is none."""

    agent_id = serializers.UUIDField(read_only=True, allow_null=True)
    agent_name = serializers.CharField(read_only=True, allow_null=True)
    secret_refs = serializers.DictField(
        child=serializers.DictField(child=serializers.CharField()), read_only=True
    )


class HostedRunnerBlockerSerializer(serializers.Serializer):
    code = serializers.CharField(read_only=True)
    message = serializers.CharField(read_only=True)
    docs_path = serializers.CharField(read_only=True, required=False, allow_blank=True)


class AgentConnectAvailabilityResponseSerializer(serializers.Serializer):
    reading_enabled = serializers.BooleanField(read_only=True)
    github_app_configured = serializers.BooleanField(read_only=True, required=False)
    hosted_runner_ready = serializers.BooleanField(read_only=True, required=False)
    hosted_runner_blockers = HostedRunnerBlockerSerializer(
        many=True, read_only=True, required=False
    )


class AgentFoundCheckResponseSerializer(serializers.Serializer):
    found_checked_at = serializers.DateTimeField(read_only=True)

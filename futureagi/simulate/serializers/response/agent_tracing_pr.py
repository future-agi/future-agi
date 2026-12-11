from rest_framework import serializers

from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.api_serializers import ViewerReadOnlyErrorSerializer


class AgentTracingPullRequestResponseSerializer(serializers.Serializer):
    pr_url = serializers.URLField(
        help_text="GitHub URL of the opened or existing draft pull request.",
    )
    pr_number = serializers.IntegerField(
        min_value=1,
        help_text="Pull request number on the agent's GitHub repository.",
    )
    branch = serializers.CharField(
        help_text="Deterministic branch name holding the traceAI setup commit.",
    )
    created = serializers.BooleanField(
        help_text="True when a new pull request was opened; false when an existing open PR on the branch was returned.",
    )
    language = serializers.ChoiceField(
        choices=("python", "node", "go", "java", "dotnet", "ruby", "unknown"),
        help_text="Detected repository language used to tailor traceAI setup files.",
    )
    files_changed = serializers.ListField(
        child=serializers.CharField(),
        help_text="Repository-relative file paths included in the draft pull request.",
    )


class AgentTracingPullRequestForbiddenSerializer(ViewerReadOnlyErrorSerializer):
    """403 for a Viewer role refusal or insufficient GitHub App write permissions."""

    code = serializers.ChoiceField(
        choices=(
            ApiErrorCode.VIEWER_READ_ONLY.value,
            "tracing_pr_github_no_write_access",
        ),
        required=False,
        allow_blank=True,
    )
    detail = serializers.CharField(required=False, allow_blank=True)
    error = serializers.CharField(required=False)
    retryable = serializers.BooleanField(required=False)

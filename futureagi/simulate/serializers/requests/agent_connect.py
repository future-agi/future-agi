from rest_framework import serializers

from simulate.credential_validation import (
    MAX_AGENT_ENV_NAMES,
    MAX_CHOICE_NAMES,
    MAX_ENV_CHOICES,
    check_credential_values,
    filter_user_environment_names,
    usable_env_choices,
)
from simulate.serializers.harness_job import (
    BLANK_OR_SUBFOLDER_PATTERN,
    SecretReferenceSerializer,
)
from simulate.serializers.requests.production_project import (
    ProductionProjectFieldsMixin,
)
from tfc.utils.api_serializers import StrictInputSerializer

GITHUB_ONLY_FIELDS = (
    "repository",
    "ref",
    "visibility",
    "installation_id",
    "repository_id",
)


class ConnectedAgentQuerySerializer(StrictInputSerializer):
    """A Vapi or Retell assistant, or a LiveKit agent name and URL, an environment
    build names."""

    connector = serializers.ChoiceField(
        choices=("vapi", "retell", "retell_chat", "livekit")
    )
    assistant_id = serializers.CharField(
        max_length=255, required=False, allow_blank=True
    )
    agent_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    livekit_url = serializers.CharField(
        max_length=500, required=False, allow_blank=True
    )
    phone_number = serializers.CharField(
        max_length=32, required=False, allow_blank=True
    )


class AgentSourceRequestSerializer(StrictInputSerializer):
    """A source to find agents in: a GitHub repository at a branch, or an upload."""

    kind = serializers.ChoiceField(choices=("github", "archive"))
    repository = serializers.RegexField(
        r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", required=False
    )
    ref = serializers.RegexField(r"^[A-Za-z0-9._/-]+$", required=False)
    visibility = serializers.ChoiceField(
        choices=("public", "private"), default="public"
    )
    installation_id = serializers.CharField(max_length=255, required=False)
    repository_id = serializers.IntegerField(min_value=1, required=False)
    archive_artifact_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        if attrs["kind"] == "github":
            if not attrs.get("repository"):
                raise serializers.ValidationError(
                    {"repository": "required for a github source"}
                )
            if ".." in str(attrs.get("ref") or ""):
                raise serializers.ValidationError({"ref": "not a branch or tag"})
            if attrs["visibility"] == "private" and not attrs.get("installation_id"):
                raise serializers.ValidationError(
                    {"installation_id": "required for a private repository"}
                )
            if attrs.get("archive_artifact_id"):
                raise serializers.ValidationError(
                    {"archive_artifact_id": "not part of a github source"}
                )
        else:
            if not attrs.get("archive_artifact_id"):
                raise serializers.ValidationError(
                    {"archive_artifact_id": "required for an upload"}
                )
            sent = getattr(self, "initial_data", None) or {}
            github_only = [name for name in GITHUB_ONLY_FIELDS if name in sent]
            if github_only:
                raise serializers.ValidationError(
                    dict.fromkeys(github_only, "not part of an upload")
                )
        if attrs.get("archive_artifact_id"):
            attrs["archive_artifact_id"] = str(attrs["archive_artifact_id"])
        return attrs


class AgentConnectRequestSerializer(
    ProductionProjectFieldsMixin, AgentSourceRequestSerializer
):
    """The agent picked from a source: its folder, the name it gets, and the
    environment values its code reads (names and values, kept as its credentials)."""

    name = serializers.CharField(max_length=255)
    commit_sha = serializers.RegexField(r"^[0-9a-fA-F]{40}$", required=False)
    subfolder = serializers.RegexField(
        BLANK_OR_SUBFOLDER_PATTERN, max_length=512, required=False, allow_blank=True
    )
    entry = serializers.RegexField(
        BLANK_OR_SUBFOLDER_PATTERN, max_length=512, required=False, allow_blank=True
    )
    env_values = serializers.DictField(
        child=serializers.CharField(max_length=65_536, trim_whitespace=False),
        required=False,
    )
    required_env_names = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        max_length=MAX_AGENT_ENV_NAMES,
        help_text="Names the scan found the agent requires; kept on its first version.",
    )
    required_env_choices = serializers.ListField(
        child=serializers.ListField(
            child=serializers.CharField(max_length=255), max_length=MAX_CHOICE_NAMES
        ),
        required=False,
        max_length=MAX_ENV_CHOICES,
        help_text=(
            "Groups of names the scan found the agent needs one of; kept on its"
            " first version."
        ),
    )
    files = serializers.ListField(
        child=SecretReferenceSerializer(),
        required=False,
        max_length=10,
        help_text="Credential files staged through secret-files/, by their refs.",
    )

    def validate_required_env_names(self, value):
        usable = [
            name
            for name in filter_user_environment_names(value)
            if not check_credential_values({name: ""})
        ]
        return list(dict.fromkeys(usable))

    def validate_required_env_choices(self, value):
        return usable_env_choices(value)

    def validate_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("name the agent")
        return value.strip()

    def validate_env_values(self, value):
        problems = check_credential_values(value)
        if problems:
            raise serializers.ValidationError(problems)
        return {name: text for name, text in value.items() if text}

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("subfolder") and attrs["kind"] != "github":
            raise serializers.ValidationError(
                {"subfolder": "only a github source names a folder"}
            )
        if attrs.get("commit_sha") and attrs["kind"] != "github":
            raise serializers.ValidationError(
                {"commit_sha": "only a github source names a commit"}
            )
        return attrs

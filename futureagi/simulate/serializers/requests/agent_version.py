from rest_framework import serializers

from simulate.credential_validation import (
    STORED_PREFIX_ERROR,
    check_credential_values,
    has_encrypted_prefix,
)
from simulate.models.agent_definition import (
    AgentDefinition,
    AgentDefinitionAuthenticationChoices,
    AgentTypeChoices,
)
from simulate.serializers.harness_job import (
    HarnessAgentConfigChangeSerializer,
    SecretReferenceSerializer,
)
from simulate.serializers.requests.agent_definition import validate_storable_json_text
from simulate.temporal.constants import DEFAULT_ORG_LIMIT

# The bounds a variable name has everywhere else it is saved
# (harness_agent_versions.MAX_VARIABLE_NAME_LENGTH and MAX_REQUIRED_NAMES).
MAX_VARIABLE_NAME_LENGTH = 128
MAX_REMOVED_NAMES = 200


class AgentVersionCreateRequestSerializer(serializers.Serializer):
    """
    Request serializer for POST /agent-definitions/{id}/versions/create/.
    Validates both version creation fields and agent update fields.
    """

    # Agent update fields (all optional — only changed fields needed)
    agent_name = serializers.CharField(max_length=255, required=False)
    agent_type = serializers.ChoiceField(
        choices=AgentTypeChoices.choices, required=False
    )
    # The agent's description column is required, so null is refused here; send
    # an empty string or omit the field instead.
    description = serializers.CharField(required=False, allow_blank=True)
    provider = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    api_key = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    assistant_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    authentication_method = serializers.ChoiceField(
        choices=AgentDefinitionAuthenticationChoices.choices,
        required=False,
        allow_blank=True,
        allow_null=True,
    )
    language = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    languages = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
    )
    contact_number = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    inbound = serializers.BooleanField(required=False)
    target_speaks_first = serializers.BooleanField(required=False, allow_null=True)
    knowledge_base = serializers.UUIDField(required=False, allow_null=True)
    model = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    model_details = serializers.JSONField(required=False, allow_null=True)

    # LiveKit fields — routed to ProviderCredentials by the view, not to
    # AgentDefinition model columns.
    livekit_url = serializers.CharField(
        required=False, allow_blank=True, max_length=500
    )
    livekit_api_key = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    livekit_api_secret = serializers.CharField(
        required=False, allow_blank=True, max_length=500
    )
    livekit_agent_name = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    livekit_config_json = serializers.JSONField(required=False, allow_null=True)
    livekit_max_concurrency = serializers.IntegerField(
        required=False, min_value=1, max_value=DEFAULT_ORG_LIMIT
    )
    # Vapi public key: absent or blank carries the saved key to the new
    # version, null removes it. Never returned.
    vapi_public_key = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=500
    )

    source_version_id = serializers.UUIDField(required=False)

    # Version-specific fields
    commit_message = serializers.CharField(required=False, allow_blank=True, default="")
    observability_enabled = serializers.BooleanField(required=False)

    # -- Field-level validators --

    def validate_contact_number(self, value):
        """Allow blank/null to clear; validate E.164 format and dial policy when set."""
        if value is None or not str(value).strip():
            return value
        from simulate.serializers.requests.agent_definition import (
            validate_contact_number_value,
        )

        try:
            return validate_contact_number_value(value)
        except serializers.ValidationError as exc:
            if isinstance(exc.detail, dict) and "contact_number" in exc.detail:
                raise serializers.ValidationError(exc.detail["contact_number"]) from exc
            raise

    def validate_agent_name(self, value):
        """Ensure agent_name is not empty or whitespace-only."""
        if value is not None and not value.strip():
            raise serializers.ValidationError("Agent name cannot be empty")
        return value

    def validate_api_key(self, value):
        if has_encrypted_prefix(value):
            raise serializers.ValidationError(STORED_PREFIX_ERROR)
        return value

    def validate_livekit_api_key(self, value):
        if has_encrypted_prefix(value):
            raise serializers.ValidationError(STORED_PREFIX_ERROR)
        return value

    def validate_livekit_api_secret(self, value):
        if has_encrypted_prefix(value):
            raise serializers.ValidationError(STORED_PREFIX_ERROR)
        return value

    def validate_language(self, value):
        """Ensure language is a valid choice."""
        if value:
            valid_languages = [
                choice[0] for choice in AgentDefinition.LanguageChoices.choices
            ]
            if value not in valid_languages:
                raise serializers.ValidationError(
                    f"Invalid language. Must be one of: {', '.join(valid_languages)}"
                )
        return value

    def validate_languages(self, value):
        """Ensure languages array items are valid."""
        if value:
            valid_languages = [
                choice[0] for choice in AgentDefinition.LanguageChoices.choices
            ]
            for lang in value:
                if lang not in valid_languages:
                    raise serializers.ValidationError(
                        f"Invalid language '{lang}'. Must be one of: "
                        f"{', '.join(valid_languages)}"
                    )
        return value

    def validate_model_details(self, value):
        return validate_storable_json_text(value, field_name="model_details")

    def validate_livekit_config_json(self, value):
        return validate_storable_json_text(value, field_name="livekit_config_json")


class AgentVersionSkillSelectorSerializer(serializers.Serializer):
    """Target selector for an attached library skill: either a label or a pinned version_id."""

    label = serializers.CharField(required=False, max_length=40)  # type: ignore[assignment]
    version_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        has_label = "label" in attrs and bool(str(attrs["label"]).strip())
        has_version = "version_id" in attrs and attrs["version_id"] is not None
        if has_label == has_version:
            raise serializers.ValidationError(
                "Choose either a label or a version_id, not both."
            )
        if has_label:
            attrs["label"] = str(attrs["label"]).strip()
            attrs.pop("version_id", None)
        else:
            attrs["version_id"] = str(attrs["version_id"])
            attrs.pop("label", None)
        return attrs


class AgentVersionSkillAttachItemSerializer(serializers.Serializer):
    """One library skill to attach (or update selector for) on the next agent version."""

    skill_id = serializers.UUIDField()
    selector = AgentVersionSkillSelectorSerializer()


MOVE_PROVIDER_CHOICES = (
    "vapi",
    "retell",
    "retell_chat",
    "livekit",
    "livekit_bridge",
)


class AgentVersionChangeRequestSerializer(serializers.Serializer):
    """One change to a connected agent, by kind: sync the branch, a new upload, a
    prompt or settings edit, changed credentials, library skill bindings, or moving
    a hosted agent to another platform or ID."""

    kind = serializers.ChoiceField(
        choices=("sync", "upload", "credentials", "manual", "skills", "move")
    )
    source_version_id = serializers.UUIDField(required=False)
    archive_artifact_id = serializers.UUIDField(required=False)
    prompt = serializers.CharField(required=False, max_length=65_536)
    settings = HarnessAgentConfigChangeSerializer(required=False)
    provider = serializers.ChoiceField(choices=MOVE_PROVIDER_CHOICES, required=False)
    assistant_id = serializers.CharField(required=False, max_length=255)
    secret_values = serializers.DictField(
        child=serializers.CharField(max_length=65_536, trim_whitespace=False),
        required=False,
    )
    # Names to take out of the agent's values, beside the ones to add or change.
    remove_names = serializers.ListField(
        child=serializers.RegexField(
            r"^[A-Za-z_][A-Za-z0-9_]*$", max_length=MAX_VARIABLE_NAME_LENGTH
        ),
        required=False,
        max_length=MAX_REMOVED_NAMES,
    )
    files = serializers.ListField(
        child=SecretReferenceSerializer(),
        required=False,
        max_length=10,
        help_text="Credential files staged through secret-files/, by their refs.",
    )
    attach = AgentVersionSkillAttachItemSerializer(many=True, required=False)
    detach = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=200,
    )

    def validate_secret_values(self, value):
        problems = check_credential_values(value)
        if problems:
            raise serializers.ValidationError(problems)
        return value

    def validate(self, attrs):
        kind = attrs["kind"]
        needed = {
            "upload": ("archive_artifact_id",),
            "manual": ("prompt", "settings"),
            "credentials": ("secret_values", "remove_names", "files"),
            "skills": ("attach", "detach"),
            "move": ("provider", "assistant_id"),
        }.get(kind, ())
        allowed = {
            "upload": ("archive_artifact_id",),
            "manual": ("prompt", "settings"),
            "credentials": (
                "secret_values",
                "remove_names",
                "files",
                "source_version_id",
            ),
            "skills": ("attach", "detach"),
            "move": ("provider", "assistant_id", "secret_values"),
        }.get(kind, ())
        if kind == "move":
            for required_field in needed:
                if not attrs.get(required_field):
                    raise serializers.ValidationError(
                        {required_field: f"required for kind {kind}"}
                    )
            trimmed_id = str(attrs.get("assistant_id") or "").strip()
            if not trimmed_id:
                raise serializers.ValidationError(
                    {"assistant_id": "required for kind move"}
                )
            attrs["assistant_id"] = trimmed_id
        elif needed and not any(name in attrs for name in needed):
            raise serializers.ValidationError({needed[0]: f"required for kind {kind}"})
        extra = [
            name
            for name in (
                "source_version_id",
                "archive_artifact_id",
                "prompt",
                "settings",
                "provider",
                "assistant_id",
                "secret_values",
                "remove_names",
                "files",
                "attach",
                "detach",
            )
            if name in attrs and name not in allowed
        ]
        if extra:
            raise serializers.ValidationError(
                {extra[0]: f"not part of a {kind} change"}
            )
        if kind == "credentials":
            if not any(
                attrs.get(name) for name in ("secret_values", "remove_names", "files")
            ):
                raise serializers.ValidationError(
                    {"secret_values": "nothing to change"}
                )
            both = sorted(
                set(attrs.get("secret_values") or {})
                & set(attrs.get("remove_names") or ())
            )
            if both:
                raise serializers.ValidationError(
                    {
                        "remove_names": "a name can't be both set and removed: "
                        + ", ".join(both)
                    }
                )
        if kind == "skills":
            attach_items = attrs.get("attach") or []
            detach_ids = attrs.get("detach") or []
            if not attach_items and not detach_ids:
                raise serializers.ValidationError({"attach": "nothing to change"})
            if len(attach_items) > 200:
                raise serializers.ValidationError(
                    {"attach": "attach at most 200 skills at once"}
                )
            attach_ids = [item["skill_id"] for item in attach_items]
            if len(attach_ids) != len(set(attach_ids)):
                raise serializers.ValidationError(
                    {"attach": "each skill_id may appear only once"}
                )
            overlap = sorted(str(sid) for sid in set(attach_ids) & set(detach_ids))
            if overlap:
                raise serializers.ValidationError(
                    {
                        "detach": "a skill can't be both attached and detached: "
                        + ", ".join(overlap)
                    }
                )
        if "settings" in attrs and not attrs["settings"]:
            raise serializers.ValidationError({"settings": "nothing to change"})
        return attrs

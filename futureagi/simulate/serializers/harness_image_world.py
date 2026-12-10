"""Request and response contracts for container-image world inspections."""

import re

from rest_framework import serializers

from simulate.models.harness_image_world import (
    PERSONAL_DATA_ACTIONS,
    RELEASE_NAME_MAX_LENGTH,
    RELEASE_NAME_REGEX,
    REVIEW_SECTIONS,
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


class HarnessImageWorldRegistryAuthSerializer(serializers.Serializer):
    """Ephemeral read-only private registry credentials (never persisted or returned)."""

    username = serializers.CharField(
        max_length=256,
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=False,
        write_only=True,
    )
    token = serializers.CharField(
        max_length=2048,
        trim_whitespace=False,
        write_only=True,
    )

    def validate_username(self, value: str) -> str:
        if _CONTROL_CHAR_RE.search(value):
            raise serializers.ValidationError(
                "Registry username contains disallowed control characters."
            )
        return value

    def validate_token(self, value: str) -> str:
        if not value.strip():
            raise serializers.ValidationError("Registry token must not be blank.")
        if _CONTROL_CHAR_RE.search(value):
            raise serializers.ValidationError(
                "Registry token contains disallowed control characters."
            )
        return value


class HarnessImageWorldInspectRequestSerializer(serializers.Serializer):
    image_ref = serializers.CharField(
        max_length=1024,
        trim_whitespace=False,
        allow_blank=True,
        help_text=(
            "OCI image reference pinned with @sha256:<64-hex> or a tagged ref "
            "(resolved and pinned to its digest during inspect)."
        ),
    )
    runtime = serializers.CharField(
        max_length=64,
        trim_whitespace=True,
        allow_blank=True,
        help_text=(
            "Container world runtime (auto, postgres_rest, postgres_mcp, "
            "mysql_rest, mysql_mcp, sqlite_rest, sqlite_mcp)."
        ),
    )
    name = serializers.RegexField(
        RELEASE_NAME_REGEX,
        max_length=RELEASE_NAME_MAX_LENGTH,
        required=False,
        allow_blank=False,
        allow_null=True,
        help_text="Optional release slug matching ^[a-z][a-z0-9_]*$.",
    )
    registry_auth = HarnessImageWorldRegistryAuthSerializer(
        required=False,
        allow_null=True,
        write_only=True,
        help_text="Optional ephemeral read-only registry credentials.",
    )


class HarnessImageWorldReviewRequestSerializer(serializers.Serializer):
    section = serializers.ChoiceField(choices=REVIEW_SECTIONS)
    approved = serializers.BooleanField()
    personal_data_actions = serializers.DictField(
        child=serializers.ChoiceField(choices=PERSONAL_DATA_ACTIONS),
        required=False,
        help_text="Optional per-column personal data action overrides keyed by 'table.column'.",
    )


class HarnessImageWorldPublishRequestSerializer(serializers.Serializer):
    name = serializers.RegexField(
        RELEASE_NAME_REGEX,
        max_length=RELEASE_NAME_MAX_LENGTH,
        required=False,
        allow_blank=False,
        allow_null=True,
        help_text="Optional release slug matching ^[a-z][a-z0-9_]*$.",
    )


class HarnessImageWorldBuildRequestSerializer(serializers.Serializer):
    name = serializers.RegexField(
        RELEASE_NAME_REGEX,
        max_length=RELEASE_NAME_MAX_LENGTH,
        required=False,
        allow_blank=False,
        allow_null=True,
        help_text="Optional release slug matching ^[a-z][a-z0-9_]*$.",
    )


class HarnessImageWorldResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    image_ref = serializers.CharField()
    runtime = serializers.CharField()
    probe_source = serializers.CharField(allow_blank=True)
    resolved_image_digest = serializers.CharField(allow_blank=True)
    status = serializers.SerializerMethodField()
    design_job_id = serializers.UUIDField(allow_null=True, read_only=True)
    tables = serializers.ListField(child=serializers.DictField())
    tools = serializers.ListField(child=serializers.DictField())
    personal_data = serializers.ListField(child=serializers.DictField())
    relationships = serializers.ListField(child=serializers.DictField())
    stages = serializers.ListField(child=serializers.DictField())
    not_read = serializers.ListField(child=serializers.DictField())
    reviews = serializers.DictField(child=serializers.BooleanField())
    checks = serializers.DictField(child=serializers.CharField())
    check_details = serializers.DictField()
    release_digest = serializers.CharField(allow_null=True, allow_blank=True)
    suite_digest = serializers.CharField(allow_null=True, allow_blank=True)
    scenario_count = serializers.IntegerField()
    inspected_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()

    def get_status(self, obj) -> str:
        from simulate.services.harness_image_worlds import effective_inspection_status

        return effective_inspection_status(obj)


class HarnessImageWorldListResponseSerializer(serializers.Serializer):
    results = HarnessImageWorldResponseSerializer(many=True)


class HarnessReleaseContainerImageSerializer(serializers.Serializer):
    """Pinned container image provenance when a release was built from a container image."""

    image_ref = serializers.CharField(allow_null=True)
    resolved_image_digest = serializers.CharField(allow_null=True)
    runtime = serializers.CharField(allow_null=True)
    inspected_at = serializers.CharField(allow_null=True)

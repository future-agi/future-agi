"""Request and response contracts for container-image world inspections."""

from rest_framework import serializers

from simulate.services.harness_image_worlds import (
    RELEASE_NAME_MAX_LENGTH,
    RELEASE_NAME_REGEX,
    REVIEW_SECTIONS,
    SUPPORTED_RUNTIMES,
)


class HarnessImageWorldInspectRequestSerializer(serializers.Serializer):
    image_ref = serializers.CharField(
        max_length=1024,
        trim_whitespace=False,
        help_text="Pinned OCI image reference with lowercase @sha256:<64-hex> digest.",
    )
    runtime = serializers.ChoiceField(
        choices=SUPPORTED_RUNTIMES,
        help_text="Container world runtime (sqlite_mcp).",
    )
    name = serializers.RegexField(
        RELEASE_NAME_REGEX,
        max_length=RELEASE_NAME_MAX_LENGTH,
        required=False,
        allow_blank=False,
        allow_null=True,
        help_text="Optional release slug matching ^[a-z][a-z0-9_]*$.",
    )


class HarnessImageWorldReviewRequestSerializer(serializers.Serializer):
    section = serializers.ChoiceField(choices=REVIEW_SECTIONS)
    approved = serializers.BooleanField()


class HarnessImageWorldPublishRequestSerializer(serializers.Serializer):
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
    status = serializers.CharField()
    error = serializers.CharField(allow_null=True, allow_blank=True)
    tables = serializers.ListField(child=serializers.DictField())
    tools = serializers.ListField(child=serializers.DictField())
    personal_data = serializers.ListField(child=serializers.DictField())
    relationships = serializers.ListField(child=serializers.DictField())
    reviews = serializers.DictField(child=serializers.BooleanField())
    checks = serializers.DictField(child=serializers.CharField())
    check_details = serializers.DictField()
    release_digest = serializers.CharField(allow_null=True, allow_blank=True)
    suite_digest = serializers.CharField(allow_null=True, allow_blank=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()

from django.utils import timezone
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccAPIKey
from agentcc.services.key_metadata import (
    PLATFORM_ALLOWED_IPS,
    RESERVED_KEY_METADATA_MESSAGE,
    key_allowed_ips,
    reserved_key_metadata_names,
    validate_allowed_ips,
)
from agentcc.validators import validate_safe_agentcc_name
from tfc.utils.api_serializers import StrictInputSerializer
from tfc.utils.serializer_fields import JsonValueField


def _validate_key_metadata(value):
    # The gateway reads these names as the key's identity, permissions,
    # workspace, billing, scope and budget, so only the platform sets them, on
    # create and on update alike.
    if reserved_key_metadata_names(value):
        raise serializers.ValidationError(RESERVED_KEY_METADATA_MESSAGE)
    return value


def _validate_allowed_ips(value):
    try:
        return validate_allowed_ips(value)
    except ValueError as exc:
        raise serializers.ValidationError(str(exc)) from exc


MAX_ACCESS_PATTERN_LENGTH = 256
MAX_ACCESS_PATTERN_WILDCARDS = 8


def _validate_access_patterns(value, *, field_label: str) -> list[str]:
    cleaned: list[str] = []
    for raw in value:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise serializers.ValidationError(
                f"Malformed {field_label.lower()} pattern {raw!r}: "
                "whitespace and control characters are not allowed."
            )
        pattern = raw.strip(" ")
        if not pattern:
            raise serializers.ValidationError(
                f"{field_label} patterns cannot be empty or whitespace-only."
            )
        if pattern == "-" or pattern.startswith("--"):
            raise serializers.ValidationError(
                f"Malformed {field_label.lower()} pattern {raw!r}: "
                "leading '-' must be followed by a non-empty pattern."
            )
        if pattern.startswith("-") and not pattern[1:].strip():
            raise serializers.ValidationError(
                f"Malformed {field_label.lower()} pattern {raw!r}: "
                "leading '-' must be followed by a non-empty pattern."
            )
        if "," in pattern:
            raise serializers.ValidationError(
                f"Malformed {field_label.lower()} pattern {raw!r}: "
                "commas are not allowed inside a single pattern."
            )
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in pattern):
            raise serializers.ValidationError(
                f"Malformed {field_label.lower()} pattern {raw!r}: "
                "whitespace and control characters are not allowed."
            )
        if len(pattern) > MAX_ACCESS_PATTERN_LENGTH:
            raise serializers.ValidationError(
                f"{field_label} pattern exceeds {MAX_ACCESS_PATTERN_LENGTH} characters."
            )
        if pattern.count("*") > MAX_ACCESS_PATTERN_WILDCARDS:
            raise serializers.ValidationError(
                f"Malformed {field_label.lower()} pattern {raw!r}: "
                f"at most {MAX_ACCESS_PATTERN_WILDCARDS} '*' wildcards are allowed."
            )
        cleaned.append(pattern)
    return list(dict.fromkeys(cleaned))


def _validate_key_expiry(value):
    # A key past its expiry authenticates nothing: the gateway refuses to
    # create one, and a stored key would stop at once.
    if value is not None and value <= timezone.now():
        raise serializers.ValidationError("Expiry must be in the future.")
    return value


def key_user_membership(user_id, organization_id):
    """The active membership of a key's person in the key's organization."""
    return OrganizationMembership.no_workspace_objects.filter(
        user_id=user_id, organization_id=organization_id, is_active=True
    )


class AgentccAPIKeySerializer(serializers.ModelSerializer):
    # The name of the person the key belongs to, for reading only. ``owner`` is
    # a free label the gateway takes as a request's user, so it is not filled in
    # from here. Someone outside the organization (support, a person who left)
    # is not named, and no address is shown.
    user_name = serializers.SerializerMethodField()
    # Whether the secret the last rotation replaced still authenticates. The
    # previous secret's hash is never returned.
    previous_secret_active = serializers.SerializerMethodField()
    allowed_ips = serializers.SerializerMethodField()

    def get_user_name(self, instance) -> str:
        if instance.user_id is None:
            return ""
        # The key list reads this for all its keys in one query.
        in_organization = getattr(instance, "user_in_organization", None)
        if in_organization is None:
            in_organization = key_user_membership(
                instance.user_id, instance.organization_id
            ).exists()
        return instance.user.name if in_organization else ""

    def get_previous_secret_active(self, instance):
        return instance.status == AgentccAPIKey.ACTIVE and (
            instance.previous_secret_active()
        )

    @swagger_serializer_method(
        serializer_or_field=serializers.ListField(child=serializers.CharField())
    )
    def get_allowed_ips(self, instance):
        return key_allowed_ips(instance.metadata)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if (
            data.get("status") == "active"
            and instance.expires_at is not None
            and instance.expires_at <= timezone.now()
        ):
            data["status"] = "expired"
        if (
            isinstance(data.get("metadata"), dict)
            and PLATFORM_ALLOWED_IPS in data["metadata"]
        ):
            meta = dict(data["metadata"])
            meta.pop(PLATFORM_ALLOWED_IPS, None)
            data["metadata"] = meta
        return data

    class Meta:
        model = AgentccAPIKey
        fields = [
            "id",
            "project",
            "user",
            "user_name",
            "gateway_key_id",
            "key_prefix",
            "name",
            "owner",
            "status",
            "allowed_models",
            "allowed_providers",
            "allowed_ips",
            "metadata",
            "metadata_enforcement",
            "last_used_at",
            "expires_at",
            "previous_key_prefix",
            "previous_key_expires_at",
            "previous_secret_active",
            "secret_rotated_at",
            "organization",
            "workspace",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "gateway_key_id",
            "key_prefix",
            "previous_key_prefix",
            "previous_key_expires_at",
            "secret_rotated_at",
            "status",
            "organization",
            "workspace",
            "created_at",
            "updated_at",
        ]


class AgentccAPIKeyListItemSerializer(serializers.Serializer):
    """List response fields are always present, including nullable values."""

    id = serializers.UUIDField()
    project = serializers.UUIDField(allow_null=True)
    user = serializers.UUIDField(allow_null=True)
    user_name = serializers.CharField(allow_blank=True)
    gateway_key_id = serializers.CharField(max_length=255)
    key_prefix = serializers.CharField(max_length=20, allow_blank=True)
    name = serializers.CharField(max_length=255)
    owner = serializers.CharField(max_length=255, allow_blank=True)
    status = serializers.ChoiceField(choices=AgentccAPIKey.STATUS_CHOICES)
    allowed_models = serializers.ListField(child=serializers.CharField())
    allowed_providers = serializers.ListField(child=serializers.CharField())
    allowed_ips = serializers.ListField(child=serializers.CharField())
    metadata = serializers.JSONField()
    metadata_enforcement = serializers.ChoiceField(
        choices=AgentccAPIKey.METADATA_ENFORCEMENT_CHOICES
    )
    last_used_at = serializers.DateTimeField(allow_null=True)
    expires_at = serializers.DateTimeField(allow_null=True)
    # Secret rotation state. The key drawer and the rotate dialog read these
    # from list rows to show a running grace period.
    previous_key_prefix = serializers.CharField(max_length=20, allow_blank=True)
    previous_key_expires_at = serializers.DateTimeField(allow_null=True)
    previous_secret_active = serializers.BooleanField()
    secret_rotated_at = serializers.DateTimeField(allow_null=True)
    organization = serializers.UUIDField()
    workspace = serializers.UUIDField(allow_null=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class AgentccAPIKeyListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccAPIKeyListItemSerializer(many=True)


class AgentccAPIKeyUpdateSerializer(StrictInputSerializer):
    name = serializers.CharField(max_length=255, required=False)
    owner = serializers.CharField(max_length=255, required=False, allow_blank=True)
    allowed_models = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False), required=False
    )
    allowed_providers = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False), required=False
    )
    allowed_ips = serializers.ListField(child=serializers.CharField(), required=False)
    metadata = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    metadata_enforcement = serializers.ChoiceField(
        choices=AgentccAPIKey.METADATA_ENFORCEMENT_CHOICES, required=False
    )
    # Null removes the expiry; left out, the stored one stays.
    expires_at = serializers.DateTimeField(required=False, allow_null=True)

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_metadata(self, value):
        return _validate_key_metadata(value)

    def validate_allowed_ips(self, value):
        return _validate_allowed_ips(value)

    def validate_allowed_models(self, value):
        return _validate_access_patterns(value, field_label="Model")

    def validate_allowed_providers(self, value):
        return _validate_access_patterns(value, field_label="Provider")

    def validate_expires_at(self, value):
        return _validate_key_expiry(value)


class AgentccAPIKeyCreateSerializer(StrictInputSerializer):
    gateway_id = serializers.CharField(
        max_length=255, required=False, allow_blank=True, allow_null=True
    )
    project_id = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(max_length=255)
    owner = serializers.CharField(
        max_length=255, required=False, default="", allow_blank=True
    )
    allowed_models = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False),
        required=False,
        default=list,
    )
    allowed_providers = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False),
        required=False,
        default=list,
    )
    metadata = serializers.DictField(required=False, default=dict)
    metadata_enforcement = serializers.ChoiceField(
        choices=AgentccAPIKey.METADATA_ENFORCEMENT_CHOICES,
        required=False,
        default="off",
    )
    expires_at = serializers.DateTimeField(
        required=False, allow_null=True, default=None
    )
    log_content = serializers.CharField(
        max_length=64, required=False, allow_blank=True, allow_null=True
    )
    rate_limit_rpm = serializers.IntegerField(
        required=False, min_value=1, allow_null=True
    )
    rate_limit_tpm = serializers.IntegerField(
        required=False, min_value=1, allow_null=True
    )
    allowed_ips = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    rotates_key_id = serializers.UUIDField(required=False, allow_null=True)
    revoke_rotated_key = serializers.BooleanField(required=False, default=False)

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_metadata(self, value):
        return _validate_key_metadata(value)

    def validate_allowed_ips(self, value):
        return _validate_allowed_ips(value)

    def validate_allowed_models(self, value):
        return _validate_access_patterns(value, field_label="Model")

    def validate_allowed_providers(self, value):
        return _validate_access_patterns(value, field_label="Provider")

    def validate_expires_at(self, value):
        return _validate_key_expiry(value)

    def validate(self, attrs):
        if attrs.get("revoke_rotated_key") and not attrs.get("rotates_key_id"):
            raise serializers.ValidationError(
                {"revoke_rotated_key": "revoke_rotated_key requires rotates_key_id."}
            )
        return attrs


class AgentccAPIKeyRotationSerializer(serializers.Serializer):
    """The two fields that make a create request a rotation of ``rotates_key_id``.

    The page sends its copy of the key's settings beside them. Those are not
    read: the key keeps its stored settings.
    """

    rotates_key_id = serializers.UUIDField()
    revoke_rotated_key = serializers.BooleanField()

    def validate_revoke_rotated_key(self, value):
        if not value:
            raise serializers.ValidationError(
                "Rotating a key ends its old secret, so this must be true."
            )
        return value


class AgentccAPIKeyRotateSecretSerializer(StrictInputSerializer):
    """How long the secret a rotation replaces keeps working."""

    grace_period = serializers.ChoiceField(
        choices=[
            ("none", "None: the old secret stops within about a minute"),
            ("1h", "1 hour"),
            ("24h", "24 hours"),
            ("7d", "7 days"),
            ("30d", "30 days"),
        ],
        required=False,
        default="24h",
    )


class AgentccAPIKeyDetailSerializer(AgentccAPIKeySerializer):
    """A key as its detail page reads it: with the previous secret's use.

    The two usage fields are read from the request logs since the last
    rotation (``key_rotation.previous_secret_usage``); both are null for a key
    that was never rotated.
    """

    previous_secret_last_used_at = serializers.SerializerMethodField()
    previous_secret_request_count = serializers.SerializerMethodField()

    class Meta(AgentccAPIKeySerializer.Meta):
        fields = [
            *AgentccAPIKeySerializer.Meta.fields,
            "previous_secret_last_used_at",
            "previous_secret_request_count",
        ]

    def _previous_secret_usage(self, instance):
        from agentcc.services.key_rotation import previous_secret_usage

        cache = self.__dict__.setdefault("_usage_by_key", {})
        if instance.pk not in cache:
            cache[instance.pk] = previous_secret_usage(instance)
        return cache[instance.pk]

    @swagger_serializer_method(
        serializer_or_field=serializers.DateTimeField(allow_null=True)
    )
    def get_previous_secret_last_used_at(self, instance):
        value = self._previous_secret_usage(instance).get("last_used_at")
        return value.isoformat() if value else None

    @swagger_serializer_method(
        serializer_or_field=serializers.IntegerField(allow_null=True)
    )
    def get_previous_secret_request_count(self, instance):
        return self._previous_secret_usage(instance).get("request_count")


class AgentccAPIKeyWithWarningSerializer(AgentccAPIKeySerializer):
    """A key a secret change returned, with a warning when the gateway missed it."""

    warning = serializers.CharField(read_only=True, required=False)

    class Meta(AgentccAPIKeySerializer.Meta):
        fields = [*AgentccAPIKeySerializer.Meta.fields, "warning"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        warning = self.context.get("warning")
        if warning:
            data["warning"] = warning
        return data


class AgentccAPIKeyRotateSecretResultSerializer(AgentccAPIKeyWithWarningSerializer):
    """A rotated key, with its new secret: the only response that holds it."""

    key = serializers.SerializerMethodField()
    grace_period = serializers.SerializerMethodField()

    class Meta(AgentccAPIKeyWithWarningSerializer.Meta):
        fields = [
            *AgentccAPIKeyWithWarningSerializer.Meta.fields,
            "key",
            "grace_period",
        ]

    @swagger_serializer_method(serializer_or_field=serializers.CharField())
    def get_key(self, instance):
        return self.context["raw_key"]

    @swagger_serializer_method(serializer_or_field=serializers.CharField())
    def get_grace_period(self, instance):
        return self.context["grace_period"]


class AgentccAPIKeyRotateSecretResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccAPIKeyRotateSecretResultSerializer()


class AgentccAPIKeyEndGracePeriodResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccAPIKeyWithWarningSerializer()


class AgentccAPIKeyDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccAPIKeyDetailSerializer()


class AgentccAPIKeyLimitsResultSerializer(serializers.Serializer):
    """Gateway usage and limit snapshot for one API key."""

    object = serializers.CharField(required=False, allow_blank=True)
    key_id = serializers.CharField(required=False, allow_blank=True)
    rate_limits = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    budgets = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        required=False,
    )
    credits = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    account_pools = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        required=False,
    )
    resets_at = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class AgentccAPIKeyLimitsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccAPIKeyLimitsResultSerializer()

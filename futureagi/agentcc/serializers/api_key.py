from django.utils import timezone
from rest_framework import serializers

from agentcc.models import AgentccAPIKey
from agentcc.services.key_metadata import (
    RESERVED_KEY_METADATA_MESSAGE,
    reserved_key_metadata_names,
)
from agentcc.validators import validate_safe_agentcc_name
from tfc.utils.api_serializers import StrictInputSerializer


def _validate_key_metadata(value):
    # The gateway reads these names as the key's identity, permissions,
    # workspace, billing, scope and budget, so only the platform sets them, on
    # create and on update alike.
    if reserved_key_metadata_names(value):
        raise serializers.ValidationError(RESERVED_KEY_METADATA_MESSAGE)
    return value


class AgentccAPIKeySerializer(serializers.ModelSerializer):
    # Whether the secret the last rotation replaced still authenticates. The
    # previous secret's hash is never returned.
    previous_secret_active = serializers.SerializerMethodField()

    def get_previous_secret_active(self, instance):
        return instance.status == AgentccAPIKey.ACTIVE and (
            instance.previous_secret_active()
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if (
            data.get("status") == "active"
            and instance.expires_at is not None
            and instance.expires_at <= timezone.now()
        ):
            data["status"] = "expired"
        return data

    class Meta:
        model = AgentccAPIKey
        fields = [
            "id",
            "project",
            "user",
            "gateway_key_id",
            "key_prefix",
            "name",
            "owner",
            "status",
            "allowed_models",
            "allowed_providers",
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


class AgentccAPIKeyUpdateSerializer(StrictInputSerializer):
    name = serializers.CharField(max_length=255, required=False)
    owner = serializers.CharField(max_length=255, required=False, allow_blank=True)
    allowed_models = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    allowed_providers = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    metadata = serializers.DictField(required=False)
    metadata_enforcement = serializers.ChoiceField(
        choices=AgentccAPIKey.METADATA_ENFORCEMENT_CHOICES, required=False
    )

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def validate_metadata(self, value):
        return _validate_key_metadata(value)


class AgentccAPIKeyCreateSerializer(serializers.Serializer):
    project_id = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(max_length=255)
    owner = serializers.CharField(
        max_length=255, required=False, default="", allow_blank=True
    )
    allowed_models = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    allowed_providers = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    metadata = serializers.DictField(required=False, default=dict)
    metadata_enforcement = serializers.ChoiceField(
        choices=AgentccAPIKey.METADATA_ENFORCEMENT_CHOICES,
        required=False,
        default="off",
    )

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def validate_metadata(self, value):
        return _validate_key_metadata(value)


class AgentccAPIKeyRotateSecretSerializer(StrictInputSerializer):
    """How long the secret a rotation replaces keeps working."""

    grace_period = serializers.ChoiceField(
        choices=[
            ("none", "None: the old secret stops at once"),
            ("1h", "1 hour"),
            ("24h", "24 hours"),
            ("7d", "7 days"),
            ("30d", "30 days"),
        ],
        required=False,
        default="24h",
    )


class AgentccAPIKeyRotateSecretResultSerializer(AgentccAPIKeySerializer):
    """A rotated key, with its new secret: the only response that holds it."""

    key = serializers.CharField(read_only=True)
    grace_period = serializers.CharField(read_only=True)
    warning = serializers.CharField(read_only=True, required=False)

    class Meta(AgentccAPIKeySerializer.Meta):
        fields = [
            *AgentccAPIKeySerializer.Meta.fields,
            "key",
            "grace_period",
            "warning",
        ]


class AgentccAPIKeyRotateSecretResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccAPIKeyRotateSecretResultSerializer()


class AgentccAPIKeyResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccAPIKeySerializer()

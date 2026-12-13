from django.utils import timezone
from rest_framework import serializers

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


def _validate_key_metadata(value):
    # The gateway reads these names as the key's identity, permissions,
    # workspace, billing, scope and budget, so only the platform sets them, on
    # create and on update alike.
    if reserved_key_metadata_names(value):
        raise serializers.ValidationError(RESERVED_KEY_METADATA_MESSAGE)
    return value


class AgentccAPIKeySerializer(serializers.ModelSerializer):
    def to_representation(self, instance):
        data = super().to_representation(instance)
        if (
            data.get("status") == "active"
            and instance.expires_at is not None
            and instance.expires_at <= timezone.now()
        ):
            data["status"] = "expired"
        data["allowed_ips"] = key_allowed_ips(getattr(instance, "metadata", None))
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
            "organization",
            "workspace",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "gateway_key_id",
            "key_prefix",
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
    allowed_ips = serializers.ListField(child=serializers.CharField(), required=False)
    metadata = serializers.DictField(required=False)
    metadata_enforcement = serializers.ChoiceField(
        choices=AgentccAPIKey.METADATA_ENFORCEMENT_CHOICES, required=False
    )

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_allowed_ips(self, value):
        try:
            return validate_allowed_ips(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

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
    allowed_ips = serializers.ListField(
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
            raise serializers.ValidationError(str(exc)) from exc

    def validate_allowed_ips(self, value):
        try:
            return validate_allowed_ips(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_metadata(self, value):
        return _validate_key_metadata(value)

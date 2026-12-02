from rest_framework import serializers

from agentcc.models import AgentccAPIKey
from agentcc.services.key_metadata import (
    RESERVED_KEY_METADATA_MESSAGE,
    reserved_key_metadata_names,
)
from agentcc.validators import (
    validate_key_access_patterns,
    validate_safe_agentcc_name,
)
from tfc.utils.api_serializers import StrictInputSerializer


def _validate_key_metadata(value):
    # The gateway reads these names as the key's identity and permissions
    # (organization, key type, access groups, RBAC team and role, guardrail
    # override), so only the platform sets them.
    if reserved_key_metadata_names(value):
        raise serializers.ValidationError(RESERVED_KEY_METADATA_MESSAGE)
    return value


class KeyAccessPatternsMixin:
    """Validates allowed_models and allowed_providers as access patterns.

    A name may use '*' to match any run of characters, and a leading '-' to
    exclude what it matches; an exclude wins over an include.
    """

    def _validate_patterns(self, value):
        try:
            return validate_key_access_patterns(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def validate_allowed_models(self, value):
        return self._validate_patterns(value)

    def validate_allowed_providers(self, value):
        return self._validate_patterns(value)


class AgentccAPIKeySerializer(serializers.ModelSerializer):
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


class AgentccAPIKeyUpdateSerializer(KeyAccessPatternsMixin, StrictInputSerializer):
    name = serializers.CharField(max_length=255, required=False)
    owner = serializers.CharField(max_length=255, required=False, allow_blank=True)
    allowed_models = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    allowed_providers = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    metadata = serializers.DictField(required=False)

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def validate_metadata(self, value):
        return _validate_key_metadata(value)


class AgentccAPIKeyCreateSerializer(KeyAccessPatternsMixin, serializers.Serializer):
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

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def validate_metadata(self, value):
        return _validate_key_metadata(value)


class AgentccAPIKeyAccessPreviewRequestSerializer(
    KeyAccessPatternsMixin, StrictInputSerializer
):
    """Candidate rules to test against a key's recent requests. Saves nothing."""

    allowed_models = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    allowed_providers = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )

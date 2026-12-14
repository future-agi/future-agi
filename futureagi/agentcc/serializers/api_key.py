import copy
import uuid
from datetime import UTC, datetime

from rest_framework import serializers

from agentcc.models import AgentccAPIKey
from agentcc.services.auth_bridge import (
    GATEWAY_KEY_MAX_BYTES,
    gateway_key_payload_size,
)
from agentcc.services.key_metadata import (
    PLATFORM_SPEECH_RELAY,
    RESERVED_KEY_METADATA_MESSAGE,
    platform_speech_relay,
    reserved_key_metadata_names,
)
from agentcc.validators import validate_safe_agentcc_name
from tfc.utils.api_serializers import StrictInputSerializer

GATEWAY_KEY_TOO_LARGE_MESSAGE = (
    "The gateway cannot load this key: its name, owner, models, providers and "
    f"metadata together are over the {GATEWAY_KEY_MAX_BYTES >> 10} KiB one key "
    "may take. Remove models, providers or metadata."
)


def _validate_key_metadata(value):
    # The gateway reads these names as the key's identity and permissions
    # (organization, key type, access groups, RBAC team and role, guardrail
    # override), so only the platform sets them.
    if reserved_key_metadata_names(value):
        raise serializers.ValidationError(RESERVED_KEY_METADATA_MESSAGE)
    return value


def _new_key_at_its_largest(attrs):
    """A key about to be created, as the gateway would load it, with every
    field the platform fills in at its longest: its ID, hash, prefix and
    organization are not known until the gateway issues the key. The ID and
    prefix lengths are AgentccAPIKey's max_length for those fields."""
    return AgentccAPIKey(
        gateway_key_id="k" * 255,
        key_hash="0" * 64,
        key_prefix="k" * 20,
        organization_id=uuid.UUID(int=0),
        name=attrs.get("name", ""),
        owner=attrs.get("owner", ""),
        allowed_models=attrs.get("allowed_models") or [],
        allowed_providers=attrs.get("allowed_providers") or [],
        metadata=attrs.get("metadata") or {},
        expires_at=datetime.max.replace(tzinfo=UTC),
    )


def _updated_key(stored, attrs):
    """``stored`` with ``attrs`` applied, as ``update_key`` would save it."""
    key = copy.copy(stored)
    for field in ("name", "owner", "allowed_models", "allowed_providers"):
        if field in attrs:
            setattr(key, field, attrs[field])
    if "metadata" in attrs:
        metadata = dict(attrs["metadata"])
        # update_key keeps the platform's speech marker a key already has.
        if platform_speech_relay(stored.metadata, stored.gateway_key_id):
            marker = stored.metadata[PLATFORM_SPEECH_RELAY]
            metadata[PLATFORM_SPEECH_RELAY] = marker
        key.metadata = metadata
    return key


def _validate_gateway_key_size(key, before=None):
    """Refuse ``key`` when the gateway could not load it: over
    ``GATEWAY_KEY_MAX_BYTES``, or not writable as JSON. ``before`` is the size
    of the stored key a change starts from: a key already over the limit can
    still be changed as long as the change does not make it larger."""
    after = gateway_key_payload_size(key)
    if after is not None and after <= GATEWAY_KEY_MAX_BYTES:
        return
    if after is not None and before is not None and after <= before:
        return
    raise serializers.ValidationError(GATEWAY_KEY_TOO_LARGE_MESSAGE)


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

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def validate_metadata(self, value):
        return _validate_key_metadata(value)

    def validate(self, attrs):
        # The key being changed comes in the context as "api_key"; it is
        # measured with the change applied.
        stored = self.context.get("api_key")
        if stored is not None:
            _validate_gateway_key_size(
                _updated_key(stored, attrs),
                before=gateway_key_payload_size(stored),
            )
        return attrs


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

    def validate_name(self, value):
        try:
            return validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc))

    def validate_metadata(self, value):
        return _validate_key_metadata(value)

    def validate(self, attrs):
        _validate_gateway_key_size(_new_key_at_its_largest(attrs))
        return attrs

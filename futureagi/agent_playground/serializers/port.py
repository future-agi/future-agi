from rest_framework import serializers

from agent_playground.models.choices import RESERVED_NAME_RE, PortDirection
from agent_playground.models.port import Port
from agent_playground.utils.reference_locks import (
    ReferenceChecks,
    port_reference_unusable,
)


def reference_checks(serializer) -> ReferenceChecks:
    """Return the reference-check answers shared by one serialization pass.

    They live in the root serializer's context, so nested node and port
    serializers check each linked version once per response.
    """
    context = serializer.context
    checks: ReferenceChecks = context.setdefault("reference_checks", {})
    return checks


def redact_port_data(data: dict) -> dict:
    """
    Blank the fields of a serialized port that come from a referenced graph.

    The port keeps its own id, key, direction and required flag so the
    response shape stays the same; name, schema, default, metadata and the
    linked port id are emptied.
    """
    data["display_name"] = ""
    data["data_schema"] = {}
    data["default_value"] = None
    data["metadata"] = {}
    data["ref_port_id"] = None
    return data


class PortCreateSerializer(serializers.Serializer):
    """Port data inside CreateNodeSerializer (FE-generated ID)."""

    id = serializers.UUIDField(required=True, help_text="FE-generated UUID")
    key = serializers.CharField(required=True, max_length=100)
    display_name = serializers.CharField(required=True, max_length=100)
    direction = serializers.ChoiceField(required=True, choices=PortDirection.choices)
    data_schema = serializers.JSONField(required=False, default=dict)
    ref_port_id = serializers.UUIDField(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        if attrs.get("direction") == PortDirection.OUTPUT and RESERVED_NAME_RE.search(
            attrs.get("display_name", "")
        ):
            raise serializers.ValidationError(
                {
                    "display_name": "Output port display_name cannot contain "
                    "reserved characters: . [ ] { }"
                }
            )
        return attrs


class UpdatePortSerializer(serializers.Serializer):
    """Serializer for PATCH /ports/{port_id}/."""

    display_name = serializers.CharField(required=True, max_length=100)


class PortReadSerializer(serializers.ModelSerializer):
    """Serializer for reading port data in responses."""

    ref_port_id = serializers.UUIDField(
        source="ref_port.id", read_only=True, default=None
    )

    class Meta:
        model = Port
        fields = [
            "id",
            "key",
            "display_name",
            "direction",
            "data_schema",
            "required",
            "default_value",
            "metadata",
            "ref_port_id",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if isinstance(instance, Port) and port_reference_unusable(
            instance, reference_checks(self)
        ):
            # Ports of a subgraph node mirror the referenced graph; describe
            # them only when the node's graph may use that graph, and for a
            # port left from an earlier link, that earlier version too. This
            # is the one place a serialized port is blanked.
            redact_port_data(data)
        return data


class PortWriteSerializer(serializers.Serializer):
    """Serializer for writing port data in requests."""

    id = serializers.UUIDField(
        required=True, help_text="Frontend-generated UUID for the port"
    )
    key = serializers.CharField(required=True, max_length=100)
    display_name = serializers.CharField(required=True, max_length=100)
    direction = serializers.ChoiceField(required=True, choices=PortDirection.choices)
    data_schema = serializers.JSONField(required=False, default=dict)
    required = serializers.BooleanField(required=False, default=True)
    default_value = serializers.JSONField(required=False, allow_null=True, default=None)
    metadata = serializers.JSONField(required=False, default=dict)
    ref_port_id = serializers.UUIDField(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        if attrs.get("direction") == PortDirection.OUTPUT and RESERVED_NAME_RE.search(
            attrs.get("display_name", "")
        ):
            raise serializers.ValidationError(
                {
                    "display_name": "Output port display_name cannot contain "
                    "reserved characters: . [ ] { }"
                }
            )
        return attrs

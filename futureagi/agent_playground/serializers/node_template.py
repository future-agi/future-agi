from typing import Any

from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from agent_playground.models.node_template import NodeTemplate
from agent_playground.serializers.node import _validate_config_object
from agent_playground.services.handlers import get_handler
from agent_playground.templates._registry import (
    Availability,
    TemplateForm,
    TemplatePresentation,
    template_availability,
    template_code_copy,
    template_form,
    template_presentation,
)

CONTRACT_VERSION = 1


class NodeTemplatePresentationSerializer(serializers.Serializer):
    icon = serializers.CharField()
    color = serializers.CharField()
    palette_order = serializers.IntegerField()
    output_handles = serializers.ChoiceField(choices=["single", "per_port"])
    port_label = serializers.CharField(allow_null=True)
    run_output = serializers.JSONField(allow_null=True)


class NodeTemplateFormSerializer(serializers.Serializer):
    config_schema = serializers.JSONField()
    ui_schema = serializers.JSONField()
    default_config = serializers.JSONField()


class NodeTemplatePortsSerializer(serializers.Serializer):
    derives_ports = serializers.BooleanField()


class NodeTemplateAvailabilitySerializer(serializers.Serializer):
    palette = serializers.BooleanField()
    editable = serializers.BooleanField()
    reason = serializers.CharField(allow_null=True)


class _CodeCopySerializer(serializers.ModelSerializer):
    """Serves the code copy of the code-owned fields over the stored copy."""

    def to_representation(self, instance: NodeTemplate) -> dict[str, Any]:
        data = super().to_representation(instance)
        data.update(template_code_copy(instance.name))
        return data


class NodeTemplateListSerializer(_CodeCopySerializer):
    """List entry: stored identity plus builder hints from the code registry."""

    contract_version = serializers.SerializerMethodField()
    presentation = serializers.SerializerMethodField()
    form = serializers.SerializerMethodField()
    ports = serializers.SerializerMethodField()
    availability = serializers.SerializerMethodField()

    class Meta:
        model = NodeTemplate
        fields = [
            "id",
            "name",
            "display_name",
            "description",
            "icon",
            "categories",
            "contract_version",
            "presentation",
            "form",
            "ports",
            "availability",
        ]
        read_only_fields = fields

    @swagger_serializer_method(serializer_or_field=serializers.IntegerField())
    def get_contract_version(self, obj: NodeTemplate) -> int:
        return CONTRACT_VERSION

    @swagger_serializer_method(serializer_or_field=NodeTemplatePresentationSerializer)
    def get_presentation(self, obj: NodeTemplate) -> TemplatePresentation:
        return template_presentation(obj.name)

    @swagger_serializer_method(serializer_or_field=NodeTemplateFormSerializer)
    def get_form(self, obj: NodeTemplate) -> TemplateForm:
        return template_form(obj.name, obj.config_schema)

    @swagger_serializer_method(serializer_or_field=NodeTemplatePortsSerializer)
    def get_ports(self, obj: NodeTemplate) -> dict[str, Any]:
        return {"derives_ports": get_handler(template_name=obj.name).derives_ports}

    @swagger_serializer_method(serializer_or_field=NodeTemplateAvailabilitySerializer)
    def get_availability(self, obj: NodeTemplate) -> Availability:
        return template_availability(obj.name, self.context.get("request"))


class NodeTemplateListResultSerializer(serializers.Serializer):
    node_templates = NodeTemplateListSerializer(many=True)


class NodeTemplateListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = NodeTemplateListResultSerializer()


class NodeTemplateDetailSerializer(_CodeCopySerializer):
    """Full detail serializer for node templates."""

    class Meta:
        model = NodeTemplate
        fields = [
            "id",
            "name",
            "display_name",
            "description",
            "icon",
            "categories",
            "input_definition",
            "output_definition",
            "input_mode",
            "output_mode",
            "config_schema",
        ]
        read_only_fields = fields


class DerivePortsRequestSerializer(serializers.Serializer):
    config = serializers.JSONField()

    def validate_config(self, value: Any) -> dict[str, Any]:
        return _validate_config_object(value)


class DerivedInputPortSerializer(serializers.Serializer):
    name = serializers.CharField()


class DerivedOutputPortSerializer(serializers.Serializer):
    name = serializers.CharField()
    metadata = serializers.JSONField()


class DerivePortsResultSerializer(serializers.Serializer):
    derives_ports = serializers.BooleanField()
    inputs = DerivedInputPortSerializer(many=True)
    outputs = DerivedOutputPortSerializer(many=True)
    errors = serializers.ListField(  # type: ignore[assignment]  # shadows Serializer.errors
        child=serializers.CharField()
    )


class DerivePortsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = DerivePortsResultSerializer()

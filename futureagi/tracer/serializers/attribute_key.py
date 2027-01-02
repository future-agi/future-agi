"""Exact span-attribute keys are opaque UTF-8 data, not normalized text."""

from rest_framework import serializers

from tracer.utils.attribute_suggestion_contract import (
    ATTRIBUTE_KEY_MAX_UTF8_BYTES,
    validate_exact_attribute_key,
)
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE, reserved_value_key

_KEY_DESCRIPTION = (
    f"Nonempty exact attribute key, at most {ATTRIBUTE_KEY_MAX_UTF8_BYTES} UTF-8 bytes. "
    "Whitespace, controls and case are preserved."
)


class ExactAttributeKeyField(serializers.Field):
    class Meta:
        swagger_schema_fields = {
            "type": "string",
            "minLength": 1,
            "description": _KEY_DESCRIPTION,
        }

    def __init__(self, **kwargs):
        # Query Parameters do not receive Meta.swagger_schema_fields in drf-yasg.
        kwargs.setdefault("help_text", _KEY_DESCRIPTION)
        super().__init__(**kwargs)

    def get_value(self, dictionary):
        # DRF otherwise treats optional QueryDict q="" as an omitted field.
        return dictionary.get(self.field_name, serializers.empty)

    def to_internal_value(self, data):
        try:
            return validate_exact_attribute_key(data)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def to_representation(self, value):
        return value


class ExactValueAttributeKeyField(ExactAttributeKeyField):
    """The key whose stored values a request reads back.

    Names of skill file-read evidence, and the ``fi`` and ``fi.skill``
    containers that hold it, are refused, as the readers refuse them: their
    values are never served. Key searches keep ``ExactAttributeKeyField``,
    which lists names only."""

    def to_internal_value(self, data):
        key = super().to_internal_value(data)
        if reserved_value_key(key):
            raise serializers.ValidationError(RESERVED_KEY_MESSAGE)
        return key

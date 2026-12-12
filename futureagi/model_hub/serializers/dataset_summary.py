"""Strict query contracts for the three existing Dataset Summary reads."""

import re
from uuid import UUID

from rest_framework import serializers


class UUIDCSVField(serializers.CharField):
    """A nonempty CSV of UUIDs; an empty member is never a wildcard."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            return list(dict.fromkeys(UUID(part.strip()) for part in value.split(",")))
        except (ValueError, AttributeError, TypeError):
            raise serializers.ValidationError(
                "Expected a comma-separated UUID list."
            ) from None


class SavedVersionField(serializers.CharField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if len(value) > 64:
            raise serializers.ValidationError("Version selector is too long.")
        if re.fullmatch(r"[0-9]+", value) and int(value) > 0:
            return int(value)
        try:
            return UUID(value)
        except (ValueError, AttributeError, TypeError):
            raise serializers.ValidationError(
                "Expected a version UUID or positive number."
            ) from None


class DatasetSummaryQuerySerializer(serializers.Serializer):
    split_ids = UUIDCSVField(required=False)
    version = SavedVersionField(required=False)

    def to_internal_value(self, data):
        errors = {key: ["Unknown field."] for key in set(data) - set(self.fields)}
        if hasattr(data, "getlist"):
            errors.update(
                {
                    key: ["Supply each parameter once."]
                    for key in data
                    if len(data.getlist(key)) != 1
                }
            )
        if errors:
            raise serializers.ValidationError(errors)
        if hasattr(data, "getlist"):
            # Query parameters are not HTML form fields: explicit blanks must
            # reach field validation rather than becoming omitted optional values.
            data = dict(data.items())
        return super().to_internal_value(data)


class DatasetEvalSummaryQuerySerializer(DatasetSummaryQuerySerializer):
    column_ids = UUIDCSVField(required=False)


class DatasetPromptSummaryQuerySerializer(DatasetSummaryQuerySerializer):
    prompt_ids = UUIDCSVField(required=False)

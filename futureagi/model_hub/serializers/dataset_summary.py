"""Query contract for the Dataset Summary scope (split and saved version)."""

import re
from uuid import UUID

from rest_framework import serializers

MAX_SUMMARY_SPLITS = 100
SCOPE_PARAMS = ("split_ids", "version")


class UUIDCSVField(serializers.CharField):
    """A nonempty CSV of UUIDs; an empty member is never a wildcard."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            ids = list(dict.fromkeys(UUID(part.strip()) for part in value.split(",")))
        except (ValueError, AttributeError, TypeError):
            raise serializers.ValidationError(
                "Expected a comma-separated UUID list."
            ) from None
        if len(ids) > MAX_SUMMARY_SPLITS:
            raise serializers.ValidationError(
                f"Choose at most {MAX_SUMMARY_SPLITS} splits."
            )
        return ids


class SavedVersionField(serializers.CharField):
    """A saved dataset version, by id or by its position number."""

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
    split_ids = UUIDCSVField(
        required=False,
        help_text="Comma-separated split ids. Only rows in these splits are summarized.",
    )
    version = SavedVersionField(
        required=False,
        help_text="Saved dataset version, by id or number.",
    )

    def to_internal_value(self, data):
        if hasattr(data, "getlist"):
            repeated = {
                key: ["Supply each parameter once."]
                for key in SCOPE_PARAMS
                if len(data.getlist(key)) > 1
            }
            if repeated:
                raise serializers.ValidationError(repeated)
            # Query parameters are not HTML form fields: an explicit blank
            # (``?split_ids=``) must fail validation rather than be treated
            # as an omitted value, which would summarize the whole dataset.
            data = {key: data.get(key) for key in SCOPE_PARAMS if key in data}
        return super().to_internal_value(data)

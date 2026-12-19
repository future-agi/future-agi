"""The notification filter of a webhook or an email alert, typed for the API
contract (TH-15429).

The fields give the OpenAPI schema the filter's real shape, the same one the
gateway contract types as ``AlertRuleFilter``. Validation and normalization
stay in ``agentcc.services.notification_filters.normalize_filters``, so a
filter is checked, trimmed and de-duplicated the same way wherever it is
saved, and refused with the same messages.
"""

from rest_framework import serializers
from rest_framework.fields import empty

from agentcc.services.notification_filters import (
    MAX_VALUE_LENGTH,
    STATUS_CLASSES,
    FilterError,
    normalize_filters,
)


class NotificationFiltersSerializer(serializers.Serializer):
    api_keys = serializers.ListField(
        child=serializers.CharField(max_length=MAX_VALUE_LENGTH),
        required=False,
        help_text=(
            "Gateway key ids (gateway_key_id). A key name also matches, but is "
            "not unique and stops matching when the key is renamed. Exact and "
            "case-sensitive."
        ),
    )
    metadata = serializers.DictField(
        child=serializers.ListField(
            child=serializers.CharField(max_length=MAX_VALUE_LENGTH)
        ),
        required=False,
        help_text=(
            "x-agentcc-metadata key (application, service, featureId ...) to "
            "the values that match. Exact and case-sensitive."
        ),
    )
    status_classes = serializers.ListField(
        child=serializers.ChoiceField(choices=STATUS_CLASSES),
        required=False,
        help_text="4xx, 5xx or provider. Narrows error.occurred only.",
    )

    def run_validation(self, data=empty):
        # normalize_filters is the validator; its message is the field's
        # error, as a plain list like any other field's.
        is_empty, data = self.validate_empty_values(data)
        if is_empty:
            return data
        try:
            return normalize_filters(data)
        except FilterError as exc:
            raise serializers.ValidationError([str(exc)]) from exc

    def to_representation(self, instance):
        return instance if isinstance(instance, dict) else {}

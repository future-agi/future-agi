"""Request and response shapes of the public automation rules API."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.services.public_query.automation_rules import (
    DEFAULT_RULES_LIMIT,
    MAX_RULES_LIMIT,
)

DESTINATIONS = ("queue", "dataset", "webhook", "add_tags")


class PublicAutomationRuleListQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(
        required=False,
        default=DEFAULT_RULES_LIMIT,
        min_value=1,
        max_value=MAX_RULES_LIMIT,
        help_text=f"Page size (1-{MAX_RULES_LIMIT}).",
    )
    cursor = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=8192,
        help_text="Opaque next_cursor from the previous page of the same query.",
    )


class PublicAutomationRuleDetailQuerySerializer(StrictInputSerializer):
    """The rule read takes no query parameters."""


class PublicAutomationRuleEnableRequestSerializer(StrictInputSerializer):
    """Enable takes no body."""


class PublicAutomationRuleDisableRequestSerializer(StrictInputSerializer):
    """Disable takes no body."""


class PublicAutomationRuleSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    destination = serializers.ChoiceField(
        choices=DESTINATIONS,
        help_text="Where matching items go. A webhook's URL and signing secret "
        "are never returned.",
    )
    queue_id = serializers.UUIDField(
        allow_null=True, help_text="The annotation queue, for a queue rule."
    )
    dataset_id = serializers.UUIDField(
        allow_null=True, help_text="The dataset, for a dataset rule."
    )
    conditions = serializers.JSONField(
        help_text="The rule's filter and source scope, as the app stores it."
    )
    sampling_rate = serializers.FloatField(
        help_text="Share of matching items routed, in percent (0-100)."
    )
    source_type = serializers.CharField(help_text="trace or observation_span.")
    enabled = serializers.BooleanField()
    trigger_frequency = serializers.CharField(
        help_text="How often the rule runs (manual, hourly, daily, ...)."
    )
    column_span_mapping = serializers.JSONField(
        help_text="For a dataset rule, which dataset column takes the span's "
        "input or output; empty otherwise."
    )
    created_at = serializers.DateTimeField()


class PublicAutomationRuleListResponseSerializer(serializers.Serializer):
    data = PublicAutomationRuleSerializer(many=True)  # type: ignore[assignment]  # shadows Serializer.data
    next_cursor = serializers.CharField(allow_null=True)
    has_more = serializers.BooleanField()


class PublicAutomationRuleResponseSerializer(serializers.Serializer):
    data = PublicAutomationRuleSerializer()  # type: ignore[assignment]  # shadows Serializer.data

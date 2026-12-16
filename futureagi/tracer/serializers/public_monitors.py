"""Request and response shapes of the public monitors API."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.services.public_query.monitors import (
    DEFAULT_MONITORS_LIMIT,
    MAX_EVENTS,
    MAX_MONITORS_LIMIT,
)

CHANNEL_KINDS = ("email", "slack", "webhook", "pagerduty", "dynatrace")


class PublicMonitorListQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(
        required=False,
        default=DEFAULT_MONITORS_LIMIT,
        min_value=1,
        max_value=MAX_MONITORS_LIMIT,
        help_text=f"Page size (1-{MAX_MONITORS_LIMIT}).",
    )
    cursor = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=8192,
        help_text="Opaque next_cursor from the previous page of the same query.",
    )


class PublicMonitorDetailQuerySerializer(StrictInputSerializer):
    """The monitor read takes no query parameters."""


class PublicMonitorMuteRequestSerializer(StrictInputSerializer):
    """Mute takes no body: a monitor has no mute-until time."""


class PublicMonitorUnmuteRequestSerializer(StrictInputSerializer):
    """Unmute takes no body."""


class PublicMonitorThresholdSerializer(serializers.Serializer):
    operator = serializers.CharField(help_text="greater_than or less_than.")
    type = serializers.CharField(
        help_text="static, percentage_change or anomaly_detection."
    )
    critical = serializers.FloatField(allow_null=True)
    warning = serializers.FloatField(allow_null=True)
    alert_frequency_minutes = serializers.IntegerField(
        help_text="How often the monitor is checked, in minutes."
    )
    metric_value = serializers.CharField(
        allow_null=True,
        help_text="For an eval with choices or a categorical feedback label, the "
        "choice whose share is watched; null otherwise.",
    )


class PublicMonitorSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    metric_type = serializers.CharField()
    metric = serializers.CharField(
        allow_null=True, help_text="Evaluation or label id, for monitors on one."
    )
    threshold = PublicMonitorThresholdSerializer()
    muted = serializers.BooleanField(
        help_text="True while the monitor is switched off: not checked, sends nothing."
    )
    channels = serializers.ListField(
        child=serializers.ChoiceField(choices=CHANNEL_KINDS),
        help_text="Kinds of delivery channel set up. Addresses, URLs and keys "
        "are never returned.",
    )
    last_triggered_at = serializers.DateTimeField(
        allow_null=True, help_text="When the monitor last raised an alert (UTC)."
    )
    created_at = serializers.DateTimeField()


class PublicMonitorEventSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    triggered_at = serializers.DateTimeField()
    resolved_at = serializers.DateTimeField(allow_null=True)
    severity = serializers.ChoiceField(choices=("critical", "warning"))
    resolved = serializers.BooleanField()


class PublicMonitorDetailSerializer(PublicMonitorSerializer):
    events = PublicMonitorEventSerializer(
        many=True, help_text=f"The latest {MAX_EVENTS} alert events, newest first."
    )


class _PageFields(serializers.Serializer):
    next_cursor = serializers.CharField(
        allow_null=True, help_text="Pass as cursor= to fetch the next page."
    )
    has_more = serializers.BooleanField()


class PublicMonitorListResponseSerializer(_PageFields):
    data = PublicMonitorSerializer(many=True)  # type: ignore[assignment]  # shadows Serializer.data


class PublicMonitorResponseSerializer(serializers.Serializer):
    data = PublicMonitorSerializer()  # type: ignore[assignment]  # shadows Serializer.data


class PublicMonitorDetailResponseSerializer(serializers.Serializer):
    data = PublicMonitorDetailSerializer()  # type: ignore[assignment]  # shadows Serializer.data

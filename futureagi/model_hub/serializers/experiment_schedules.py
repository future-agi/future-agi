from rest_framework import serializers

from model_hub.services.experiment_schedules import TIME_PATTERN, valid_timezone

MAX_NOTIFICATION_EMAILS = 10


class StrictIntegerField(serializers.IntegerField):
    """Whole JSON numbers only: no strings, floats or booleans."""

    def to_internal_value(self, data):
        if type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


class ExperimentScheduleWriteSerializer(serializers.Serializer):
    frequency = serializers.ChoiceField(choices=["off", "daily", "weekly"])
    time = serializers.CharField(required=False, default="09:00")
    weekday = StrictIntegerField(min_value=0, max_value=6, required=False, default=0)
    timezone = serializers.CharField(required=False, default=None, allow_null=True)
    threshold = StrictIntegerField(min_value=0, required=False, default=0)
    notification_emails = serializers.ListField(
        child=serializers.EmailField(),
        max_length=MAX_NOTIFICATION_EMAILS,
        required=False,
        default=list,
    )
    webhook_url = serializers.CharField(
        required=False, default=None, allow_null=True, allow_blank=True
    )

    def validate_time(self, value):
        if not TIME_PATTERN.match(value):
            raise serializers.ValidationError("time must be HH:MM (24 hour).")
        return value

    def validate_timezone(self, value):
        if value is not None and not valid_timezone(value):
            raise serializers.ValidationError("timezone must be a valid IANA name.")
        return value

    def validate_webhook_url(self, value):
        if value is None or value == "":
            return None
        from tfc.utils.webhook_delivery import validate_webhook_url

        try:
            validate_webhook_url(value, resolve=False, https_only=True)
        except Exception:  # noqa: BLE001
            raise serializers.ValidationError(
                "webhook_url must be a public https URL."
            ) from None
        return value

    class Meta:
        ref_name = "ExperimentScheduleWrite"


class ExperimentScheduleSerializer(serializers.Serializer):
    frequency = serializers.ChoiceField(choices=["off", "daily", "weekly"])
    time = serializers.CharField()
    weekday = serializers.IntegerField(min_value=0, max_value=6)
    timezone = serializers.CharField()
    threshold = serializers.IntegerField(min_value=0)
    notification_emails = serializers.ListField(child=serializers.EmailField())
    webhook_url = serializers.CharField(allow_null=True)
    next_run_at = serializers.DateTimeField(allow_null=True)
    last_run_at = serializers.DateTimeField(allow_null=True)

    class Meta:
        ref_name = "ExperimentSchedule"


class ExperimentScheduleResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ExperimentScheduleSerializer()

    class Meta:
        ref_name = "ExperimentScheduleResponse"

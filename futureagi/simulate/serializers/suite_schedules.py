from django.utils import timezone
from rest_framework import serializers

from simulate.models.suite_schedule import (
    MAX_SCHEDULE_TRIALS,
    SuiteSchedule,
    SuiteScheduleRun,
)
from tfc.utils.api_serializers import StrictInputSerializer


class SuiteScheduleCreateSerializer(StrictInputSerializer):
    named_suite_id = serializers.UUIDField()
    environment_version_id = serializers.UUIDField(required=False, allow_null=True)
    cadence = serializers.ChoiceField(choices=SuiteSchedule.Cadence.choices)
    hour_utc = serializers.IntegerField(min_value=0, max_value=23)
    weekday = serializers.IntegerField(
        min_value=0, max_value=6, required=False, allow_null=True
    )
    trials = serializers.IntegerField(
        min_value=1, max_value=MAX_SCHEDULE_TRIALS, required=False, default=1
    )
    regression_threshold_pts = serializers.IntegerField(
        min_value=1, max_value=100, required=False
    )


class SuiteScheduleUpdateSerializer(StrictInputSerializer):
    named_suite_id = serializers.UUIDField(required=False)
    environment_version_id = serializers.UUIDField(required=False, allow_null=True)
    cadence = serializers.ChoiceField(
        choices=SuiteSchedule.Cadence.choices, required=False
    )
    hour_utc = serializers.IntegerField(min_value=0, max_value=23, required=False)
    weekday = serializers.IntegerField(
        min_value=0, max_value=6, required=False, allow_null=True
    )
    trials = serializers.IntegerField(
        min_value=1, max_value=MAX_SCHEDULE_TRIALS, required=False
    )
    regression_threshold_pts = serializers.IntegerField(
        min_value=1, max_value=100, required=False
    )
    paused = serializers.BooleanField(required=False)


class SuiteScheduleRunSerializer(serializers.ModelSerializer):
    run_id = serializers.UUIDField(allow_null=True, read_only=True)

    class Meta:
        model = SuiteScheduleRun
        fields = [
            "id",
            "slot_at",
            "run_id",
            "test_execution_id",
            "status",
            "pass_rate",
            "previous_pass_rate",
            "regression",
            "skip_code",
            "skip_reason",
            "finished_at",
            "created_at",
        ]
        read_only_fields = fields


class SuiteScheduleSerializer(serializers.ModelSerializer):
    environment_id = serializers.UUIDField(read_only=True)
    named_suite_id = serializers.UUIDField(read_only=True)
    named_suite_name = serializers.CharField(source="named_suite.name", read_only=True)
    environment_version_id = serializers.UUIDField(read_only=True, allow_null=True)
    environment_version_number = serializers.SerializerMethodField()
    next_run_at = serializers.SerializerMethodField()
    last_run = serializers.SerializerMethodField()
    created_by_email = serializers.SerializerMethodField()

    class Meta:
        model = SuiteSchedule
        fields = [
            "id",
            "environment_id",
            "named_suite_id",
            "named_suite_name",
            "environment_version_id",
            "environment_version_number",
            "cadence",
            "hour_utc",
            "weekday",
            "trials",
            "paused",
            "regression_threshold_pts",
            "next_run_at",
            "last_run",
            "created_by_email",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_environment_version_number(self, obj):
        version = obj.environment_version
        return version.version_number if version is not None else None

    def get_next_run_at(self, obj):
        if obj.paused:
            return None
        from simulate.services.suite_schedules import next_slot

        return next_slot(obj, timezone.now()).isoformat()

    def get_last_run(self, obj):
        last = obj.runs.order_by("-slot_at").first()
        return SuiteScheduleRunSerializer(last).data if last is not None else None

    def get_created_by_email(self, obj):
        user = obj.created_by
        return user.email if user is not None else None


class SuiteScheduleListResponseSerializer(serializers.Serializer):
    schedules = SuiteScheduleSerializer(many=True)


class SuiteScheduleHistoryResponseSerializer(serializers.Serializer):
    schedule = SuiteScheduleSerializer()
    runs = SuiteScheduleRunSerializer(many=True)

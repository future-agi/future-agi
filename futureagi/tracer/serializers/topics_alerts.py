"""Request and response shapes of topic alerts (E39–E42).

E39  GET    /tracer/topics/alerts/
     GET    /tracer/topics/alerts/level/
E40  POST   /tracer/topics/alerts/
E41  PATCH  /tracer/topics/alerts/{alert_id}/
E42  DELETE /tracer/topics/alerts/{alert_id}/

Thresholds: measure kinds are fractions from 0 to 1 (measure_drop_points in
fraction points), volume_jump a percent from 1 to 1000 (50 = +50% in a day),
new_topic 0.
"""

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from tracer.serializers.topics_loop import TopicMakerSerializer
from tracer.services.topics.alerts import (
    JUDGED_KINDS,
    KINDS,
    TOPIC_ONLY_KINDS,
    threshold_problem,
)
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE, reserved_value_key
from tracer.validators import validate_slack_webhook_url

MAX_EMAILS = 5


def _https(value):
    if value in (None, ""):
        return value
    if not str(value).lower().startswith("https://"):
        raise serializers.ValidationError("Use the https:// address Slack gave you.")
    # The monitor model checks the same rule on save; checking it here makes
    # a wrong address a 400 instead of a failed save.
    try:
        validate_slack_webhook_url(value)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(exc.messages) from None
    return value


class TopicAlertsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # Leave out for every topic alert of the project, project-wide ones too.
    topic_id = serializers.UUIDField(required=False, allow_null=True)


class TopicAlertCreateRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # Null for new_topic, and for a project-wide drop or growth alert.
    topic_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    lens = serializers.CharField(max_length=64, default="want")
    kind = serializers.ChoiceField(choices=KINDS)
    measure = serializers.CharField(max_length=128, default="resolution_rate")
    threshold = serializers.FloatField(required=False, default=0)
    slack_webhook_url = serializers.URLField(
        required=False, allow_null=True, allow_blank=True, default=None, max_length=1000
    )
    emails = serializers.ListField(
        child=serializers.EmailField(), required=False, default=list
    )
    name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=200, default=None
    )

    def validate_slack_webhook_url(self, value):
        return _https(value)

    def validate_emails(self, value):
        if len(value) > MAX_EMAILS:
            raise serializers.ValidationError(f"Up to {MAX_EMAILS} emails.")
        return value

    def validate_measure(self, value):
        # A span attribute whose values are never read back (skill file-read
        # evidence and its containers) cannot be an alert's measure.
        text = value.strip()
        if text.startswith("attr:") and reserved_value_key(text[len("attr:") :]):
            raise serializers.ValidationError(RESERVED_KEY_MESSAGE)
        return value

    def validate(self, attrs):
        kind = attrs["kind"]
        if kind == "new_topic":
            if attrs.get("topic_id"):
                raise serializers.ValidationError(
                    {"topic_id": "A new-topic alert watches a grouping, not a topic."}
                )
            attrs["threshold"] = 0.0
        elif kind in TOPIC_ONLY_KINDS and not attrs.get("topic_id"):
            raise serializers.ValidationError({"topic_id": "Pick a topic."})
        problem = threshold_problem(kind, attrs.get("threshold"))
        if problem:
            raise serializers.ValidationError({"threshold": problem})
        return attrs


class TopicAlertUpdateRequestSerializer(serializers.Serializer):
    threshold = serializers.FloatField(required=False)
    is_mute = serializers.BooleanField(required=False)
    # Blank keeps the saved webhook; null removes it.
    slack_webhook_url = serializers.URLField(
        required=False, allow_null=True, allow_blank=True, max_length=1000
    )
    emails = serializers.ListField(child=serializers.EmailField(), required=False)
    kind = serializers.ChoiceField(choices=KINDS, required=False)

    def validate_slack_webhook_url(self, value):
        return _https(value)

    def validate_emails(self, value):
        if len(value) > MAX_EMAILS:
            raise serializers.ValidationError(f"Up to {MAX_EMAILS} emails.")
        return value


class TopicAlertSendToSerializer(serializers.Serializer):
    """Where an alert sends to. With nothing here it is still judged, but nobody
    is told: an address takes itself off by the link in its mail."""

    slack = serializers.BooleanField()
    emails = serializers.ListField(child=serializers.CharField())
    # A webhook, PagerDuty or Dynatrace, which no form of Topics sets.
    other = serializers.BooleanField()


class TopicAlertLevelSerializer(serializers.Serializer):
    """Whether the topic holds enough units to judge a measure's level: its
    ``units`` of the last ``days`` against the ``needed``."""

    judged = serializers.BooleanField()
    units = serializers.IntegerField()
    needed = serializers.IntegerField()
    days = serializers.IntegerField()
    # When a count is judged at the earliest: it takes a full week of the
    # project's units before the days it reads. Null once there is one.
    judged_from = serializers.CharField(allow_null=True)
    # What a count is held against now: its line, less while the project has
    # fewer units than usual. Null for a measure, or where none is judged.
    line = serializers.FloatField(allow_null=True)
    # How far over its line, or under it, a rate must be to be past it: chance
    # moves the rate of so few units by less. Null for a count, and without a
    # line.
    margin_over = serializers.FloatField(allow_null=True)
    margin_under = serializers.FloatField(allow_null=True)


class TopicAlertLevelQuerySerializer(serializers.Serializer):
    """What a new alert would judge, asked before it is saved."""

    project_id = serializers.UUIDField()
    topic_id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=JUDGED_KINDS)
    measure = serializers.CharField(max_length=128, default="resolution_rate")
    # The alert's line: units a day, or a share. Without one (0) the measure is
    # read by itself, and a goal for it is suggested; a count needs one.
    threshold = serializers.FloatField(required=False, default=0)

    def validate(self, attrs):
        if attrs["kind"] == "volume_below" or attrs["threshold"]:
            problem = threshold_problem(attrs["kind"], attrs["threshold"])
            if problem:
                raise serializers.ValidationError({"threshold": problem})
        return attrs


class TopicAlertNowSerializer(serializers.Serializer):
    # The measure as the check reads it now (units a day for a count), or null
    # where there are too few units to judge.
    value = serializers.FloatField(allow_null=True)
    level = TopicAlertLevelSerializer()
    # The goal the pages would suggest from the days the check reads, for a count
    # (units a day) and for a rate asked for without a line, and whether the
    # rate is behind. Null otherwise, and where there is none.
    goal = serializers.FloatField(allow_null=True)
    behind = serializers.BooleanField(allow_null=True)


class TopicAlertNowResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicAlertNowSerializer()


class TopicAlertRowSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    topic_id = serializers.CharField(allow_null=True)
    lens = serializers.CharField()
    kind = serializers.ChoiceField(choices=KINDS)
    measure = serializers.CharField()
    threshold = serializers.FloatField(allow_null=True)
    status = serializers.ChoiceField(choices=("on", "muted", "disabled"))
    # topic_hidden | topic_merged | topic_gone, null when not disabled.
    disabled_reason = serializers.CharField(allow_null=True)
    frequency_min = serializers.IntegerField()
    send_to = TopicAlertSendToSerializer()
    last_value = serializers.FloatField(allow_null=True)
    fires_now = serializers.BooleanField()
    # Null for a condition that sets no level, or when it was not read.
    level = TopicAlertLevelSerializer(allow_null=True)
    made_by = TopicMakerSerializer(allow_null=True)
    created_at = serializers.CharField(allow_null=True)


class TopicAlertListSerializer(serializers.Serializer):
    alerts = TopicAlertRowSerializer(many=True)


class TopicAlertListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicAlertListSerializer()


class TopicAlertSerializer(serializers.Serializer):
    alert = TopicAlertRowSerializer()


class TopicAlertResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicAlertSerializer()


class TopicAlertDeletedSerializer(serializers.Serializer):
    deleted = serializers.BooleanField()


class TopicAlertDeletedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicAlertDeletedSerializer()

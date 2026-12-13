"""Contracts of the public eval task routes (``/tracer/public/v1/``)."""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.models.eval_task import RunType

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
MAX_CURSOR_CHARS = 512


class PublicEvalTaskListQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_LIMIT,
        default=DEFAULT_LIMIT,
        help_text=f"Tasks per page, at most {MAX_LIMIT}.",
    )
    cursor = serializers.CharField(
        required=False,
        max_length=MAX_CURSOR_CHARS,
        help_text="`next_cursor` of the previous page.",
    )


class PublicEvalTaskSamplingAttributeSerializer(serializers.Serializer):
    source = serializers.CharField(  # type: ignore[assignment]  # shadows Field.source
        help_text="span, resource or metadata."
    )
    key = serializers.CharField(help_text="The attribute key.")


class PublicEvalTaskSamplingPolicySerializer(serializers.Serializer):
    """The shape of a stored sampling policy, never its values."""

    mode = serializers.CharField(
        allow_null=True,
        help_text="closed (a fixed past window) or live; null if unrecognised.",
    )
    sampling_unit = serializers.CharField(
        allow_null=True,
        help_text=(
            "What one sample is: span, trace, session, user or attribute; "
            "null if unrecognised."
        ),
    )
    default_rate = serializers.FloatField(
        allow_null=True,
        help_text=(
            "Percentage (0-100) sampled outside every stratum; null when the "
            "default stratum uses a target count instead."
        ),
    )
    group_by = PublicEvalTaskSamplingAttributeSerializer(
        many=True, help_text="Attributes the sample is stratified by (keys only)."
    )
    strata_count = serializers.IntegerField(
        help_text="Number of named strata. Their names and filters are not shown."
    )


class PublicEvalTaskSamplingSerializer(serializers.Serializer):
    sampling_rate = serializers.FloatField(allow_null=True)
    sampling_policy = PublicEvalTaskSamplingPolicySerializer(
        allow_null=True,
        help_text=(
            "A summary of the task's sampling policy, null when it has none. "
            "Stratum names, filter values, panels and cell quotas are never "
            "returned."
        ),
    )


class PublicEvalTaskSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True)
    status = serializers.CharField(allow_null=True)
    run_type = serializers.CharField(allow_null=True)
    sampling = PublicEvalTaskSamplingSerializer()
    weekly_spend_limit_usd = serializers.CharField(
        allow_null=True, help_text="The weekly cap in USD; null when there is none."
    )
    spend_this_week_usd = serializers.CharField(
        allow_null=True,
        help_text=(
            "Evaluator USD recorded since Monday 00:00 UTC, the figure the "
            "spend gate uses; null when any charge of the week is unknown."
        ),
    )
    spend_limit_reached = serializers.BooleanField(
        help_text="True when the spend gate would stop the task now."
    )
    has_run_condition = serializers.BooleanField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class PublicEvalTaskListResponseSerializer(serializers.Serializer):
    data = PublicEvalTaskSerializer(many=True)  # type: ignore[assignment]  # shadows Serializer.data
    next_cursor = serializers.CharField(allow_null=True)
    has_more = serializers.BooleanField()


class PublicEvalTaskTransitionResponseSerializer(serializers.Serializer):
    message = serializers.CharField()
    task = PublicEvalTaskSerializer()


class PublicEvalTaskCreateRequestSerializer(StrictInputSerializer):
    """The body of a create. Values are checked by the app's own create path,
    so a value it refuses answers with the app's message."""

    name = serializers.CharField(help_text="The task's name, 1-255 characters.")
    eval_config_ids = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="Eval configs of this project to run; at least one.",
    )
    filters = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "Which rows the task evaluates, in the app's eval task filter "
            "format. The task is always limited to this project."
        ),
    )
    sampling_rate = serializers.FloatField(
        help_text="Percentage (1-100) of matching rows evaluated."
    )
    run_type = serializers.ChoiceField(
        choices=RunType.choices,
        help_text=(
            "continuous evaluates new rows as they arrive; historical "
            "evaluates past rows and needs a row limit, which this route "
            "does not take."
        ),
    )
    weekly_spend_limit_usd = serializers.DecimalField(
        max_digits=18,
        decimal_places=6,
        required=False,
        allow_null=True,
        help_text=(
            "Soft weekly spend limit in USD; null or absent means no limit. "
            "Resets Monday 00:00 UTC."
        ),
    )

    def validate_filters(self, value):
        # The app's create pins ``project_id`` into the object before its
        # serializer runs, so a non-object would fail there with a generic
        # message. Refuse it here with the app's filter field message.
        if value not in (None, "") and not isinstance(value, dict):
            raise serializers.ValidationError("Eval task filters must be an object.")
        return value

"""RL path B's runs API: what a trainer sends to start a run and what it reads back."""

from decimal import Decimal

from rest_framework import serializers

from simulate.credential_validation import STORED_PREFIX_ERROR, has_encrypted_prefix
from simulate.models.run_policy import MAX_RUN_CREDITS
from simulate.services.rl_harness import (
    DEFAULT_CONTEXT_TOKENS,
    DEFAULT_MAX_CALLS,
    DEFAULT_TIMEOUT_SECONDS,
    KNOWN_HARNESSES,
    MAX_CONTEXT_TOKENS,
    MAX_MAX_CALLS,
    MAX_TIMEOUT_SECONDS,
    MIN_CONTEXT_TOKENS,
    MIN_MAX_CALLS,
    MIN_TIMEOUT_SECONDS,
)


class RlHarnessSerializer(serializers.Serializer):
    """CLI harness configuration for multi-harness Path B runs and evaluations."""

    names = serializers.ListField(
        child=serializers.ChoiceField(choices=KNOWN_HARNESSES),
        allow_empty=False,
        error_messages={"empty": "harness.names must be non-empty."},
    )
    max_calls = serializers.IntegerField(
        required=False,
        default=DEFAULT_MAX_CALLS,
        min_value=MIN_MAX_CALLS,
        max_value=MAX_MAX_CALLS,
    )
    timeout_seconds = serializers.IntegerField(
        required=False,
        default=DEFAULT_TIMEOUT_SECONDS,
        min_value=MIN_TIMEOUT_SECONDS,
        max_value=MAX_TIMEOUT_SECONDS,
    )
    context_tokens = serializers.IntegerField(
        required=False,
        default=DEFAULT_CONTEXT_TOKENS,
        min_value=MIN_CONTEXT_TOKENS,
        max_value=MAX_CONTEXT_TOKENS,
    )

    def validate_names(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError(
                "harness.names must not contain duplicates."
            )
        return value

    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - set(self.fields):
            raise serializers.ValidationError(
                "harness is {names, max_calls, timeout_seconds, context_tokens} and nothing else."
            )
        return super().to_internal_value(data)


class RlPolicySerializer(serializers.Serializer):
    """The trainer's model endpoint. Where it points is checked by the service."""

    base_url = serializers.CharField()
    api_key = serializers.CharField(write_only=True, trim_whitespace=True)
    url_mode = serializers.ChoiceField(
        choices=("header", "path"), required=False, default="header"
    )
    model = serializers.CharField(required=False, allow_blank=False, max_length=255)

    def validate_api_key(self, value):
        if has_encrypted_prefix(value):
            raise serializers.ValidationError(STORED_PREFIX_ERROR)
        return value

    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - set(self.fields):
            raise serializers.ValidationError(
                "policy is {base_url, api_key, url_mode, model} and nothing else."
            )
        return super().to_internal_value(data)


class RlRunRequestSerializer(serializers.Serializer):
    """A train-split run; the split is not a field, so naming one is an unknown field."""

    env_name = serializers.CharField(required=False, allow_blank=True)
    task_specs = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_null=True,
        allow_empty=False,
        error_messages={
            "empty": "task_specs must be non-empty, or omit it to run the whole train split."
        },
    )
    trials = serializers.IntegerField(
        required=False, default=1, min_value=1, max_value=20
    )
    lock_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    release_digest = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=160
    )
    parallelism = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=8, default=None
    )
    policy = RlPolicySerializer()
    harness = RlHarnessSerializer(required=False, allow_null=True)
    training_run = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    round = serializers.IntegerField(required=False, allow_null=True)
    checkpoint = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    max_credits = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        coerce_to_string=False,
        min_value=Decimal("0.01"),
        max_value=Decimal(str(MAX_RUN_CREDITS)),
        required=False,
        allow_null=True,
        help_text=(
            "Per-run credit limit at list rates. Omitting it uses the workspace maximum "
            "if one is configured; a value above the workspace maximum is refused. "
            "Here 1 credit is always $1.00."
        ),
    )


class RlPolicyViewSerializer(serializers.Serializer):
    base_url = serializers.CharField()
    model = serializers.CharField(required=False, allow_null=True)


class RlRunErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()


class RlRunSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    env_name = serializers.CharField()
    split = serializers.CharField()
    task_specs = serializers.ListField(child=serializers.CharField())
    trials = serializers.IntegerField()
    parallelism = serializers.IntegerField()
    episodes = serializers.IntegerField()
    policy = RlPolicyViewSerializer()
    state = serializers.CharField()
    training_run = serializers.CharField(required=False, allow_null=True)
    round = serializers.IntegerField(required=False, allow_null=True)
    checkpoint = serializers.CharField(required=False, allow_null=True)
    cancel_reason = serializers.CharField(allow_null=True)
    error = RlRunErrorSerializer(allow_null=True)


class RlRunsQuerySerializer(serializers.Serializer):
    env_name = serializers.CharField(required=False, allow_blank=True)


class RlRunsSerializer(serializers.Serializer):
    runs = RlRunSerializer(many=True)


class RlReleaseRefSerializer(serializers.Serializer):
    name = serializers.CharField()
    digest = serializers.CharField()


class RlProvenanceSerializer(serializers.Serializer):
    environment = RlReleaseRefSerializer()
    suite = RlReleaseRefSerializer()
    task = serializers.CharField()
    split = serializers.CharField()


class RlObservationsSerializer(serializers.Serializer):
    # Each task sub-goal's outcome (true, false, or null when undecided); never part of the reward.
    sub_goals = serializers.DictField(child=serializers.BooleanField(allow_null=True))


class RlEpisodeGradingSerializer(serializers.Serializer):
    graded = serializers.BooleanField()
    status = serializers.CharField()
    code = serializers.CharField(allow_null=True)
    detail = serializers.CharField(allow_null=True)
    reward_definition = serializers.CharField()
    provenance = RlProvenanceSerializer()
    observations = RlObservationsSerializer()


class RlTranscriptLineSerializer(serializers.Serializer):
    role = serializers.CharField()
    content = serializers.CharField(allow_blank=True)
    kind = serializers.CharField(required=False)
    tool_calls = serializers.ListField(child=serializers.JSONField(), required=False)


class RlEpisodeSerializer(serializers.Serializer):
    episode_id = serializers.UUIDField()
    task_spec = serializers.CharField()
    trial_index = serializers.IntegerField()
    attempt_number = serializers.IntegerField(allow_null=True)
    attempt_id = serializers.CharField(allow_null=True)
    finished = serializers.BooleanField()
    reward = serializers.FloatField(allow_null=True)
    grading = RlEpisodeGradingSerializer(allow_null=True)
    transcript = RlTranscriptLineSerializer(many=True, allow_null=True)
    policy_calls = serializers.IntegerField(allow_null=True)
    harness = serializers.CharField(required=False, allow_null=True)
    tool_calls = serializers.IntegerField(required=False, allow_null=True)
    stop_reason = serializers.CharField(required=False, allow_null=True)


MAX_EPISODES_WITH_TOOL_CALLS = 50


class RlRunEpisodesQuerySerializer(serializers.Serializer):
    finished = serializers.BooleanField(required=False, allow_null=True, default=None)
    limit = serializers.IntegerField(
        required=False, min_value=1, max_value=500, default=100
    )
    offset = serializers.IntegerField(required=False, min_value=0, default=0)
    include_tool_calls = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        # With tool calls the page is capped, not refused: released clients ask
        # for limit=500 and follow has_more/next_offset, so a smaller page keeps
        # them working.
        attrs = super().validate(attrs)
        if (
            attrs.get("include_tool_calls")
            and attrs.get("limit", 100) > MAX_EPISODES_WITH_TOOL_CALLS
        ):
            attrs["limit"] = MAX_EPISODES_WITH_TOOL_CALLS
        return attrs


class RlRunEpisodesSerializer(RlRunSerializer):
    # The run with its episodes listed, plus pagination metadata for the slice.
    episodes = RlEpisodeSerializer(many=True)  # type: ignore[assignment]
    total = serializers.IntegerField()
    has_more = serializers.BooleanField()
    next_offset = serializers.IntegerField(allow_null=True)

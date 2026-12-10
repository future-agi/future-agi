"""RL path B's runs API: what a trainer sends to start a run and what it reads back."""

from rest_framework import serializers


class RlPolicySerializer(serializers.Serializer):
    """The trainer's model endpoint. Where it points is checked by the service."""

    base_url = serializers.CharField()
    api_key = serializers.CharField(write_only=True, trim_whitespace=True)

    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - set(self.fields):
            raise serializers.ValidationError(
                "policy is {base_url, api_key} and nothing else."
            )
        return super().to_internal_value(data)


class RlRunRequestSerializer(serializers.Serializer):
    """A train-split run; the split is not a field, so naming one is an unknown field."""

    env_name = serializers.CharField(required=False, allow_blank=True)
    task_specs = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    trials = serializers.IntegerField(
        required=False, default=1, min_value=1, max_value=20
    )
    lock_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    release_digest = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=160
    )
    policy = RlPolicySerializer()
    training_run = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    round = serializers.IntegerField(required=False, allow_null=True)
    checkpoint = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )


class RlPolicyViewSerializer(serializers.Serializer):
    base_url = serializers.CharField()


class RlRunSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    env_name = serializers.CharField()
    split = serializers.CharField()
    task_specs = serializers.ListField(child=serializers.CharField())
    trials = serializers.IntegerField()
    episodes = serializers.IntegerField()
    policy = RlPolicyViewSerializer()
    state = serializers.CharField()
    training_run = serializers.CharField(required=False, allow_null=True)
    round = serializers.IntegerField(required=False, allow_null=True)
    checkpoint = serializers.CharField(required=False, allow_null=True)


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


class RlEpisodeSerializer(serializers.Serializer):
    episode_id = serializers.UUIDField()
    task_spec = serializers.CharField()
    trial_index = serializers.IntegerField()
    finished = serializers.BooleanField()
    reward = serializers.FloatField(allow_null=True)
    grading = RlEpisodeGradingSerializer(allow_null=True)
    transcript = RlTranscriptLineSerializer(many=True, allow_null=True)
    policy_calls = serializers.IntegerField(allow_null=True)


class RlRunEpisodesSerializer(RlRunSerializer):
    # The run with its episodes listed, where the run alone carries their count.
    episodes = RlEpisodeSerializer(many=True)  # type: ignore[assignment]

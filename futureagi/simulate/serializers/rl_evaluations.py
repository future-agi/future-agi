"""The RL evaluations API: what a trainer sends to score a checkpoint on the test split, and
the counts it reads back. No field names a task (per_task uses an opaque task id and is populated
only once terminal); the split is not a field."""

from rest_framework import serializers

from simulate.credential_validation import STORED_PREFIX_ERROR, has_encrypted_prefix
from simulate.serializers.rl_runs import RlHarnessSerializer, RlReleaseRefSerializer


class RlEvaluationPolicySerializer(serializers.Serializer):
    """The checkpoint's endpoint. Where it points is checked by the service; ``model`` is the
    model name the endpoint serves, needed by ``policy_only`` only."""

    base_url = serializers.CharField(max_length=2048)
    api_key = serializers.CharField(write_only=True, trim_whitespace=True)
    model = serializers.CharField(required=False, allow_blank=True, max_length=200)

    def validate_api_key(self, value):
        if has_encrypted_prefix(value):
            raise serializers.ValidationError(STORED_PREFIX_ERROR)
        return value

    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - set(self.fields):
            raise serializers.ValidationError(
                "policy is {base_url, api_key, model} and nothing else."
            )
        return super().to_internal_value(data)


class RlEvaluationRequestSerializer(serializers.Serializer):
    env_name = serializers.CharField(required=False, allow_blank=True)
    checkpoint_id = serializers.CharField(min_length=1, max_length=128)
    mode = serializers.ChoiceField(choices=["policy_only", "hosted_agent"])
    policy = RlEvaluationPolicySerializer()
    trials = serializers.IntegerField(min_value=1, max_value=3, default=1)
    agent_prompt = serializers.CharField(
        required=False, allow_blank=True, max_length=8000
    )
    harness = RlHarnessSerializer(required=False, allow_null=True)
    training_run = serializers.CharField(required=False, min_length=1, max_length=128)


class RlEvaluationPerHarnessSerializer(serializers.Serializer):
    graded = serializers.IntegerField()
    passed = serializers.IntegerField()
    failed = serializers.IntegerField()
    ungraded = serializers.IntegerField()
    pass_rate = serializers.FloatField(allow_null=True)
    pass_rate_wilson_95 = serializers.ListField(
        child=serializers.FloatField(), allow_null=True
    )
    mean_tool_calls = serializers.FloatField(allow_null=True)


class RlEvaluationProvenanceSerializer(serializers.Serializer):
    environment = RlReleaseRefSerializer()
    suite = RlReleaseRefSerializer()


class RlEvaluationPerTaskSerializer(serializers.Serializer):
    task_id = serializers.CharField()
    trials = serializers.IntegerField()
    passed = serializers.IntegerField()
    failed = serializers.IntegerField()
    ungraded = serializers.IntegerField()


class RlEvaluationSerializer(serializers.Serializer):
    evaluation_id = serializers.UUIDField()
    env_name = serializers.CharField()
    checkpoint_id = serializers.CharField()
    mode = serializers.CharField()
    split = serializers.CharField()
    state = serializers.CharField()
    stop_reason = serializers.CharField(allow_null=True)
    trials_per_task = serializers.IntegerField()
    test_tasks = serializers.IntegerField()
    total = serializers.IntegerField()
    graded = serializers.IntegerField()
    passed = serializers.IntegerField(allow_null=True)
    failed = serializers.IntegerField(allow_null=True)
    ungraded = serializers.IntegerField()
    running = serializers.IntegerField()
    waiting = serializers.IntegerField()
    ungraded_by = serializers.DictField(child=serializers.IntegerField())
    per_task = RlEvaluationPerTaskSerializer(many=True)
    pass_rate = serializers.FloatField(allow_null=True)
    pass_rate_wilson_95 = serializers.ListField(
        child=serializers.FloatField(), allow_null=True
    )
    mean_reward = serializers.FloatField(required=False, allow_null=True)
    harnesses = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    per_harness = serializers.DictField(
        child=RlEvaluationPerHarnessSerializer(), required=False, allow_null=True
    )
    coverage_too_low = serializers.BooleanField()
    limited_validation = serializers.BooleanField()
    test_exposures = serializers.IntegerField()
    reward_definition = serializers.CharField()
    provenance = RlEvaluationProvenanceSerializer()
    created_at = serializers.DateTimeField(allow_null=True)
    ended_at = serializers.DateTimeField(allow_null=True)


class RlTrainingRunFinishRequestSerializer(serializers.Serializer):
    training_run = serializers.CharField(min_length=1, max_length=128)
    env_name = serializers.CharField(required=False, allow_blank=True)
    checkpoint = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=128
    )
    trials = serializers.IntegerField(min_value=1, max_value=3, default=1)
    policy = RlEvaluationPolicySerializer(required=False, allow_null=True)


class RlTrainingRunFinishSerializer(serializers.Serializer):
    training_run = serializers.CharField()
    state = serializers.CharField()
    evaluation_id = serializers.UUIDField(allow_null=True)

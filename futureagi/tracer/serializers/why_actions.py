"""Bodies of the change explainer's verdict actions: reverting the eval that
changed to its earlier version (E49) and saving the runs that failed after a
prompt or model change, to test the next version on (E50)."""

from rest_framework import serializers

# The most failing runs one guard saves.
MAX_GUARDED = 200
CONFIRM_REVERT = "Confirm the revert."


class WhyRevertEvalRequestSerializer(serializers.Serializer):
    explanation_id = serializers.UUIDField()
    confirm = serializers.BooleanField()

    def validate_confirm(self, value):
        if value is not True:
            raise serializers.ValidationError(CONFIRM_REVERT)
        return value


class WhyRevertEvalResultSerializer(serializers.Serializer):
    eval_config_id = serializers.UUIDField()
    # "v3": the version scoring goes back to.
    version = serializers.CharField()
    # "Evals › Tone": where the change lands.
    lands = serializers.CharField()


class WhyRevertEvalResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyRevertEvalResultSerializer()


class WhyGuardRequestSerializer(serializers.Serializer):
    explanation_id = serializers.UUIDField()
    max_sessions = serializers.IntegerField(
        min_value=1, max_value=MAX_GUARDED, default=MAX_GUARDED
    )


class WhyGuardResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField()
    dataset_url = serializers.CharField()
    # Failing runs saved, one row per run.
    saved = serializers.IntegerField()
    # True when these runs were saved before: the same dataset comes back.
    existing = serializers.BooleanField()
    scenario_id = serializers.UUIDField(allow_null=True)
    simulate_url = serializers.CharField(allow_null=True)


class WhyGuardResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyGuardResultSerializer()

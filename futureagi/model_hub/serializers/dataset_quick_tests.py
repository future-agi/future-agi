"""Strict wire contract for trying a prompt, agent or HTTP endpoint on one row."""

import math

from rest_framework import serializers

from model_hub.serializers.experiments import (
    HttpExperimentEntrySerializer,
    HttpExperimentSettingsSerializer,
)
from tfc.utils.api_serializers import StrictInputSerializer
from tfc.utils.serializer_fields import JsonValueField


class QuickTestModelParamsSerializer(StrictInputSerializer):
    temperature = serializers.FloatField(required=False, min_value=0, max_value=2)
    max_tokens = serializers.IntegerField(required=False, min_value=1)
    top_p = serializers.FloatField(required=False, min_value=0, max_value=1)
    frequency_penalty = serializers.FloatField(
        required=False, min_value=-2, max_value=2
    )
    presence_penalty = serializers.FloatField(required=False, min_value=-2, max_value=2)
    response_format = serializers.CharField(required=False, max_length=200)

    def _finite(self, value):
        if not math.isfinite(value):
            raise serializers.ValidationError("Must be a finite number.")
        return value

    validate_temperature = validate_top_p = _finite
    validate_frequency_penalty = validate_presence_penalty = _finite


class QuickTestModelSerializer(StrictInputSerializer):
    id = serializers.CharField(max_length=2000)
    params = QuickTestModelParamsSerializer(required=False)


class QuickTestPromptConfigSerializer(StrictInputSerializer):
    kind = serializers.ChoiceField(choices=["prompt"])
    prompt_version_id = serializers.UUIDField()
    model = QuickTestModelSerializer()


class QuickTestAgentConfigSerializer(StrictInputSerializer):
    """What an agent entry of the full create needs (agent_id, agent_version)."""

    kind = serializers.ChoiceField(choices=["agent"])
    agent_id = serializers.UUIDField()
    agent_version = serializers.UUIDField()


class QuickTestHttpConfigSerializer(StrictInputSerializer):
    """An HTTP entry of the full create without its name: settings + mapping."""

    kind = serializers.ChoiceField(choices=["http"])
    http = HttpExperimentSettingsSerializer()
    variable_mapping = serializers.DictField(
        child=JsonValueField(), required=False, default=dict
    )

    validate_variable_mapping = HttpExperimentEntrySerializer.validate_variable_mapping


QUICK_TEST_CONFIGS = {
    "prompt": QuickTestPromptConfigSerializer,
    "agent": QuickTestAgentConfigSerializer,
    "http": QuickTestHttpConfigSerializer,
}


class QuickTestConfigSerializer(serializers.Serializer):
    """Dispatch on ``kind``; each kind is strict, so fields of another kind 400."""

    kind = serializers.ChoiceField(choices=list(QUICK_TEST_CONFIGS))

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError("Expected an object.")
        kind = data.get("kind")
        serializer = QUICK_TEST_CONFIGS.get(kind) if isinstance(kind, str) else None
        if serializer is None:
            super().to_internal_value({"kind": data.get("kind")})
            raise serializers.ValidationError({"kind": ["Unknown kind."]})
        child = serializer(data=data, context=self.context)
        child.is_valid(raise_exception=True)
        return dict(child.validated_data)


class QuickTestRequestSerializer(StrictInputSerializer):
    row_id = serializers.UUIDField()
    trials = serializers.IntegerField(min_value=1, max_value=3)
    config = QuickTestConfigSerializer()

    def validate(self, data):
        # Declared 1..3 like the iterate body; the native runner runs one trial.
        if data["trials"] != 1:
            raise serializers.ValidationError(
                "The native runner currently supports one trial."
            )
        return data


class QuickTestResultSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    experiment_id = serializers.UUIDField()


class QuickTestResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = QuickTestResultSerializer()

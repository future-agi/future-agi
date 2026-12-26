"""Validated inputs for immutable experiment row selection."""

from rest_framework import serializers

from model_hub.services.run_metadata_public import (
    public_run_metadata,
    reject_reserved_metadata_keys,
)
from model_hub.services.trial_reducers import MAX_TRIALS, REDUCER_KINDS


class ExperimentSplitRunScopeSerializer(serializers.Serializer):
    """F50-only readback while F05 is OFF; never advertises picked rows/sample."""

    split_ids = serializers.ListField(child=serializers.UUIDField(), read_only=True)
    selected_row_ids = serializers.ListField(
        child=serializers.UUIDField(), read_only=True
    )
    source_count = serializers.IntegerField(read_only=True)
    eligible_count = serializers.IntegerField(read_only=True)
    selected_count = serializers.IntegerField(read_only=True)


class ExperimentSampleSerializer(serializers.Serializer):
    size = serializers.IntegerField(min_value=1, max_value=100000)
    seed = serializers.IntegerField(min_value=0, max_value=2147483647)

    class Meta:
        swagger_schema_fields = {
            "description": (
                "Experiment run settings are on by default. When a server turns them "
                "off, a create request that sends this field is refused (HTTP 400) and "
                "experiment detail responses leave it out."
            ),
        }

    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - {"size", "seed"}:
            raise serializers.ValidationError("Unknown sample setting.")
        return super().to_internal_value(data)


class ExperimentLimitsSerializer(serializers.Serializer):
    tokens = serializers.IntegerField(min_value=1, max_value=10000000, required=False)
    messages = serializers.IntegerField(min_value=1, max_value=100000, required=False)
    cost_usd = serializers.FloatField(
        min_value=0.000001, max_value=100000, required=False
    )
    max_cost_usd = serializers.FloatField(
        min_value=0.000001,
        max_value=100000,
        required=False,
        help_text=(
            "Run-level spend cap in USD. When cumulative spend reaches this cap, "
            "the run stops with typed reason spend_cap_reached."
        ),
    )
    timeout_s = serializers.IntegerField(min_value=1, max_value=43200, required=False)

    class Meta:
        swagger_schema_fields = {
            "description": (
                "Per-row limits. tokens caps each model call's reply to the tokens the row "
                "has left; messages counts the messages sent on each model call plus its "
                "reply, summed over the row; cost_usd caps each reply to the price figure "
                "the row has left, from the model's per-token price. A call that would go "
                "over a limit is not sent, and a row whose reported usage goes over one "
                "stops with an error naming it. Token and price limits need a model with a "
                "known per-token price (cost_usd) and a provider that reports usage. "
                "timeout_s is checked before and after each model call, not during one. "
                "Experiment run settings are on by default. When a server turns them off, "
                "a create request that sends this field is refused (HTTP 400) and "
                "experiment detail responses leave it out."
            ),
        }

    def to_internal_value(self, data):
        import math

        if isinstance(data, dict) and set(data) - {
            "tokens",
            "messages",
            "cost_usd",
            "max_cost_usd",
            "timeout_s",
        }:
            raise serializers.ValidationError("Unknown per-row limit.")
        result = super().to_internal_value(data)
        if "cost_usd" in result and not math.isfinite(result["cost_usd"]):
            raise serializers.ValidationError("Cost limit must be finite.")
        if "max_cost_usd" in result and not math.isfinite(result["max_cost_usd"]):
            raise serializers.ValidationError("Run spend cap must be finite.")
        return result


class ExperimentTrialReducerSerializer(serializers.Serializer):
    """How a row's trials become its one value; ``n`` belongs to at_least alone."""

    kind = serializers.ChoiceField(choices=REDUCER_KINDS)
    n = serializers.IntegerField(
        min_value=1,
        max_value=MAX_TRIALS,
        required=False,
        help_text="With at_least: how many of the row's trials must pass.",
    )

    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - {"kind", "n"}:
            raise serializers.ValidationError("Unknown trial reducer setting.")
        return super().to_internal_value(data)

    def validate(self, attrs):
        if ("n" in attrs) != (attrs["kind"] == "at_least"):
            raise serializers.ValidationError(
                {"n": "Give n with at_least, and with no other choice."}
            )
        return dict(attrs)


class RunMetadataField(serializers.DictField):
    """Shared public boundary for stored run and experiment metadata."""

    def to_internal_value(self, data):
        reject_reserved_metadata_keys({"metadata": data})
        return super().to_internal_value(data)

    def to_representation(self, value):
        return super().to_representation(public_run_metadata(value))


class ExperimentMetadataField(RunMetadataField):
    def __init__(self, **kwargs):
        super().__init__(
            child=serializers.CharField(max_length=1000, allow_blank=True), **kwargs
        )

    def to_internal_value(self, data):
        result = super().to_internal_value(data)
        if len(result) > 50 or any(not key.strip() or len(key) > 100 for key in result):
            raise serializers.ValidationError(
                "Use at most 50 metadata entries with nonempty keys of at most 100 characters."
            )
        return result

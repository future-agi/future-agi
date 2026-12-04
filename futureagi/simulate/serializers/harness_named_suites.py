from rest_framework import serializers

from simulate.models.harness_named_suites import (
    MAX_SCENARIO_KEY_LENGTH,
    MAX_SCENARIOS_PER_SUITE,
    MAX_SUITE_DESCRIPTION_LENGTH,
    MAX_SUITE_NAME_LENGTH,
)
from tfc.utils.api_serializers import StrictInputSerializer


class HarnessNamedSuiteMemberRevisionSerializer(serializers.Serializer):
    revision = serializers.IntegerField(allow_null=True)
    digest = serializers.CharField(allow_blank=True)
    suite_version_id = serializers.UUIDField(allow_null=True)
    behind_latest = serializers.BooleanField()


class HarnessNamedSuiteSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    version = serializers.IntegerField()
    scenario_keys = serializers.ListField(child=serializers.CharField())
    revs = serializers.DictField(child=HarnessNamedSuiteMemberRevisionSerializer())
    updated_at = serializers.DateTimeField()


class HarnessNamedSuiteListResponseSerializer(serializers.Serializer):
    suites = HarnessNamedSuiteSerializer(many=True)


class HarnessScenarioNamedSuiteRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    version = serializers.IntegerField()
    behind_latest = serializers.BooleanField()


class HarnessNamedSuiteCreateSerializer(StrictInputSerializer):
    name = serializers.CharField(max_length=MAX_SUITE_NAME_LENGTH)
    description = serializers.CharField(
        max_length=MAX_SUITE_DESCRIPTION_LENGTH,
        required=False,
        default="",
        allow_blank=True,
    )
    scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SCENARIO_KEY_LENGTH),
        required=False,
        default=list,
        max_length=MAX_SCENARIOS_PER_SUITE,
    )


class HarnessNamedSuiteUpdateSerializer(StrictInputSerializer):
    name = serializers.CharField(max_length=MAX_SUITE_NAME_LENGTH, required=False)
    description = serializers.CharField(
        max_length=MAX_SUITE_DESCRIPTION_LENGTH,
        required=False,
        allow_blank=True,
    )
    add_keys = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SCENARIO_KEY_LENGTH),
        required=False,
        default=list,
        max_length=MAX_SCENARIOS_PER_SUITE,
    )
    remove_keys = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SCENARIO_KEY_LENGTH),
        required=False,
        default=list,
        max_length=MAX_SCENARIOS_PER_SUITE,
    )
    pin_latest_keys = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SCENARIO_KEY_LENGTH),
        required=False,
        default=list,
        max_length=MAX_SCENARIOS_PER_SUITE,
    )

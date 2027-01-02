from rest_framework import serializers

from simulate.models.run_calibration import (
    MAX_GRADER_KEY_LENGTH,
    MAX_OVERRIDE_NOTE_LENGTH,
    RunVerdictOverride,
)
from tfc.utils.api_serializers import StrictInputSerializer


class RunVerdictOverrideSetSerializer(StrictInputSerializer):
    call_execution_id = serializers.UUIDField()
    grader_key = serializers.CharField(max_length=MAX_GRADER_KEY_LENGTH)
    verdict = serializers.ChoiceField(choices=RunVerdictOverride.Verdict.choices)
    note = serializers.CharField(
        max_length=MAX_OVERRIDE_NOTE_LENGTH,
        required=False,
        default="",
        allow_blank=True,
    )


class RunVerdictOverrideClearSerializer(StrictInputSerializer):
    call_execution_id = serializers.UUIDField()
    grader_key = serializers.CharField(max_length=MAX_GRADER_KEY_LENGTH)


class RunVerdictOverrideListQuerySerializer(serializers.Serializer):
    grader_key = serializers.CharField(max_length=MAX_GRADER_KEY_LENGTH, required=False)


class RunVerdictOverrideSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    call_execution_id = serializers.UUIDField()
    grader_key = serializers.CharField()
    verdict = serializers.CharField()
    note = serializers.CharField(allow_blank=True)
    reviewer_id = serializers.UUIDField()
    reviewer_name = serializers.SerializerMethodField()
    is_mine = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()

    def get_reviewer_name(self, obj) -> str:
        reviewer = obj.reviewer
        return getattr(reviewer, "name", None) or getattr(reviewer, "email", None) or ""

    def get_is_mine(self, obj) -> bool:
        user = self.context.get("user")
        return user is not None and obj.reviewer_id == user.id


class RunVerdictOverrideListResponseSerializer(serializers.Serializer):
    overrides = RunVerdictOverrideSerializer(many=True)


class RunVerdictOverrideClearResponseSerializer(serializers.Serializer):
    cleared = serializers.BooleanField()


class GraderAgreementSerializer(serializers.Serializer):
    grader_key = serializers.CharField()
    name = serializers.CharField()
    eval_config_id = serializers.UUIDField(allow_null=True)
    regradable = serializers.BooleanField()
    labelled = serializers.IntegerField()
    labelled_calls = serializers.IntegerField()
    not_applicable = serializers.IntegerField()
    unscored = serializers.IntegerField()
    agreement_rate = serializers.FloatField(allow_null=True)
    cohens_kappa = serializers.FloatField(allow_null=True)
    baseline_label = serializers.CharField(allow_null=True)
    baseline_rate = serializers.FloatField(allow_null=True)


class RunAgreementResponseSerializer(serializers.Serializer):
    test_execution_id = serializers.UUIDField()
    graders = GraderAgreementSerializer(many=True)


class RunRegradeRequestSerializer(StrictInputSerializer):
    grader_key = serializers.CharField(max_length=MAX_GRADER_KEY_LENGTH)
    template_id = serializers.UUIDField(required=False)
    config = serializers.JSONField(required=False)
    mapping = serializers.JSONField(required=False)
    model = serializers.CharField(max_length=255, required=False, allow_blank=True)


class RunRegradeResponseSerializer(serializers.Serializer):
    grader_key = serializers.CharField()
    regraded_calls = serializers.ListField(child=serializers.UUIDField())
    failed_calls = serializers.ListField(child=serializers.UUIDField())
    before = GraderAgreementSerializer(allow_null=True)
    after = GraderAgreementSerializer(allow_null=True)

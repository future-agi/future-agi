"""Contracts of the version evaluations API (camelCase on the wire)."""

from rest_framework import serializers

from model_hub.serializers.contracts import ModelHubErrorResponseSerializer
from tfc.utils.api_serializers import StrictInputSerializer

_ID = serializers.RegexField(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$", max_length=128)


class VersionEvaluationTargetSerializer(StrictInputSerializer):
    agentId = serializers.CharField(max_length=200)
    version = serializers.CharField(max_length=200)
    definitionDigest = serializers.CharField(max_length=200)


class VersionEvaluationDatasetRefSerializer(StrictInputSerializer):
    source = serializers.ChoiceField(choices=["dsx"])  # type: ignore[assignment]
    datasetId = serializers.UUIDField()
    datasetVersion = serializers.UUIDField()

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        return {k: (str(v) if k != "source" else v) for k, v in value.items()}


class VersionEvaluationEvaluatorRefSerializer(StrictInputSerializer):
    templateId = serializers.UUIDField()
    version = serializers.IntegerField(min_value=1)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        value["templateId"] = str(value["templateId"])
        return value


class VersionEvaluationEndpointSerializer(StrictInputSerializer):
    protocol = serializers.ChoiceField(choices=["a2a"])
    url = serializers.CharField(max_length=2048)


class VersionEvaluationRunCredentialSerializer(StrictInputSerializer):
    token = serializers.CharField(max_length=4096, trim_whitespace=False)
    expiresAt = serializers.DateTimeField()


class VersionEvaluationCreateSerializer(StrictInputSerializer):
    evaluationId = _ID
    target = VersionEvaluationTargetSerializer()
    dataset = VersionEvaluationDatasetRefSerializer()
    evaluators = VersionEvaluationEvaluatorRefSerializer(  # type: ignore[call-arg]
        many=True, allow_empty=False, max_length=20
    )
    endpoint = VersionEvaluationEndpointSerializer()
    runCredential = VersionEvaluationRunCredentialSerializer()


class VersionEvaluationCreatedSerializer(serializers.Serializer):
    evaluationId = serializers.CharField()
    status = serializers.CharField()
    evaluatorDigest = serializers.CharField()


class VersionEvaluationCountsSerializer(serializers.Serializer):
    cases = serializers.IntegerField()
    pass_ = serializers.IntegerField(source="pass")
    fail = serializers.IntegerField()  # type: ignore[assignment]
    error = serializers.IntegerField()

    def to_representation(self, instance):
        return {
            "cases": instance["cases"],
            "pass": instance["pass"],
            "fail": instance["fail"],
            "error": instance["error"],
        }


class VersionEvaluationSerializer(serializers.Serializer):
    evaluationId = serializers.CharField()
    status = serializers.ChoiceField(
        choices=["queued", "running", "completed", "failed", "cancelled"]
    )
    target = serializers.JSONField()
    dataset = serializers.JSONField()
    evaluators = serializers.JSONField()
    evaluatorDigest = serializers.CharField()
    counts = VersionEvaluationCountsSerializer()
    failureCode = serializers.CharField(required=False)


class VersionEvaluationVerdictSerializer(serializers.Serializer):
    caseId = serializers.UUIDField()
    verdict = serializers.ChoiceField(choices=["pass", "fail", "error"])
    score = serializers.FloatField(required=False)


class VersionEvaluationVerdictPageSerializer(serializers.Serializer):
    verdicts = VersionEvaluationVerdictSerializer(many=True)
    next = serializers.CharField(allow_null=True)


class VersionEvaluationVerdictsQuerySerializer(StrictInputSerializer):
    cursor = serializers.CharField(required=False, allow_blank=True, max_length=20)


class VersionEvaluationEndpointOriginSerializer(StrictInputSerializer):
    origin = serializers.CharField(max_length=300, allow_null=True)


class VersionEvaluationErrorSerializer(ModelHubErrorResponseSerializer):
    pass

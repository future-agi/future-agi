from rest_framework import serializers

from model_hub.serializers.contracts import JsonObjectRequestField
from simulate.models import HarnessSourceReview
from simulate.serializers.harness_environment import (
    HarnessSourceDraftRefSerializer,
    HarnessSourceScenarioCitationSerializer,
)
from simulate.serializers.harness_source_selection import (
    HarnessDesignSourceSelectionSerializer,
)
from tfc.utils.api_serializers import StrictInputSerializer


class HarnessSourceScopeSerializer(StrictInputSerializer):
    kind = serializers.ChoiceField(choices=HarnessSourceReview.Owner.choices)
    id = serializers.UUIDField()
    revision = serializers.IntegerField(required=False, min_value=1)
    schema_digest = serializers.RegexField(
        r"^sha256:[0-9a-f]{64}$", max_length=71, trim_whitespace=False, required=False
    )
    environment_version_id = serializers.UUIDField(required=False)
    expected_draft = HarnessSourceDraftRefSerializer(required=False)
    target_table = serializers.CharField(required=False, max_length=255)

    def validate(self, attrs):
        fields = set(attrs) - {"kind", "id"}
        if attrs["kind"] == HarnessSourceReview.Owner.ENVIRONMENT:
            valid = fields - {"target_table"} == {
                "environment_version_id",
                "expected_draft",
            }
        else:
            if attrs["kind"] == HarnessSourceReview.Owner.DESIGN:
                fields -= {"target_table"}
            valid = fields in (set(), {"revision", "schema_digest"})
        if not valid:
            raise serializers.ValidationError(
                "Supply the basis for the selected source owner."
            )
        return attrs


class SourceSchemaRepairSerializer(StrictInputSerializer):
    source_id = serializers.CharField(max_length=255)
    text_fields = serializers.ListField(
        child=serializers.CharField(max_length=255), required=False, max_length=256
    )
    identity_fields = serializers.ListField(
        child=serializers.CharField(max_length=255), required=False, max_length=256
    )
    separate_entity = serializers.BooleanField(required=False)
    manual_relationships = serializers.BooleanField(required=False)


class HarnessSourceReviewCreateSerializer(HarnessDesignSourceSelectionSerializer):
    scope = HarnessSourceScopeSerializer()
    idempotency_key = serializers.CharField(max_length=128)
    schema_repairs: serializers.ListSerializer = serializers.ListSerializer(
        child=SourceSchemaRepairSerializer(), required=False, max_length=100
    )


class HarnessSourceReviewCancelSerializer(StrictInputSerializer):
    expected_revision = serializers.IntegerField(min_value=1)
    expected_draft_digest = serializers.RegexField(
        r"^sha256:[0-9a-f]{64}$", max_length=71, trim_whitespace=False, allow_null=True
    )


class HarnessSourceReviewReprepareSerializer(StrictInputSerializer):
    expected_revision = serializers.IntegerField(min_value=1)
    idempotency_key = serializers.CharField(max_length=128)
    target_table = serializers.CharField(required=False, max_length=255)
    schema_repairs: serializers.ListSerializer = serializers.ListSerializer(
        child=SourceSchemaRepairSerializer(),
        required=False,
        allow_empty=False,
        max_length=100,
    )

    redact_text_sources = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        allow_empty=False,
        max_length=100,
    )

    synthetic_text_sources = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        allow_empty=False,
        max_length=100,
    )

    keep_text_sources = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        allow_empty=False,
        max_length=100,
    )

    TEXT_CHOICES = (
        "redact_text_sources",
        "synthetic_text_sources",
        "keep_text_sources",
    )

    def validate(self, attrs):
        repairs = [
            key for key in ("schema_repairs", *self.TEXT_CHOICES) if key in attrs
        ]
        if ("target_table" in attrs) == bool(repairs):
            raise serializers.ValidationError(
                "Choose a destination table, or field mapping and text choices."
            )
        chosen = [source for key in self.TEXT_CHOICES for source in attrs.get(key, ())]
        if len(chosen) != len(set(chosen)):
            raise serializers.ValidationError("Choose one text choice for each source.")
        return attrs


class HarnessSourceReviewAcceptSerializer(HarnessSourceReviewCancelSerializer):
    expected_draft_digest = serializers.RegexField(
        r"^sha256:[0-9a-f]{64}$", max_length=71, trim_whitespace=False
    )
    expected_schema_digest = serializers.RegexField(
        r"^sha256:[0-9a-f]{64}$", max_length=71, trim_whitespace=False
    )
    decisions = JsonObjectRequestField()
    idempotency_key = serializers.CharField(max_length=128)


class HarnessSourceGeneratedScenarioSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    name = serializers.CharField()
    citations = HarnessSourceScenarioCitationSerializer(many=True)


class HarnessSourceScenarioGenerationSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    review_id = serializers.UUIDField()
    state = serializers.ChoiceField(
        choices=("queued", "running", "completed", "failed", "stale")
    )
    source_digest = serializers.CharField()
    generated_scenarios = HarnessSourceGeneratedScenarioSerializer(many=True)
    suite_draft = serializers.JSONField(allow_null=True)
    error = serializers.CharField(allow_null=True)
    # Failed before any paid call on unsaved scenario edits; it does not hold Save.
    failed_before_generation = serializers.BooleanField(required=False)


class HarnessSourceRefreshVersionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    version_number = serializers.IntegerField()


class HarnessSourceRefreshResultSerializer(serializers.Serializer):
    # False when the drafts were left open for the Save bar; error says why.
    saved = serializers.BooleanField()
    error = serializers.CharField(allow_null=True)
    environment_version = HarnessSourceRefreshVersionSerializer(allow_null=True)
    suite_version = HarnessSourceRefreshVersionSerializer(allow_null=True)


class HarnessSourceReviewReadSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=HarnessSourceReview.State.choices)
    revision = serializers.IntegerField()
    scope = serializers.JSONField()
    draft_digest = serializers.CharField(allow_null=True)
    preview = serializers.JSONField()
    receipt = serializers.JSONField(allow_null=True)
    expires_at = serializers.DateTimeField()
    acceptance_error = serializers.CharField(required=False, allow_null=True)
    scenario_generation = HarnessSourceScenarioGenerationSerializer(
        required=False, allow_null=True
    )
    # A source refresh only: null until its versions were made or left as drafts.
    refresh = HarnessSourceRefreshResultSerializer(required=False, allow_null=True)

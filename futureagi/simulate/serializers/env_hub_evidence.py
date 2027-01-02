"""API contract of POST /simulate/api/hub/evidence/. The evidence service validates each action."""

from __future__ import annotations

from rest_framework import serializers

from simulate.serializers.env_hub import (
    EnvHubPublicEvalCardSerializer,
    EnvHubPublicReplaySerializer,
)
from simulate.services.env_hub.evidence import EvidenceAction
from tfc.utils.serializer_fields import JsonValueField

_ACTION_CHOICES = tuple(action.value for action in EvidenceAction)


class EnvHubEvidenceRequestSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=_ACTION_CHOICES)
    version_id = serializers.UUIDField(required=False)
    evaluation_id = serializers.UUIDField(required=False)
    model_label = serializers.CharField(required=False, allow_null=True)
    baseline_card_id = serializers.UUIDField(required=False, allow_null=True)
    authors = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    links = serializers.DictField(
        child=serializers.URLField(), required=False, allow_null=True
    )
    card_id = serializers.UUIDField(required=False)
    session_id = serializers.UUIDField(required=False)
    media_artifact_id = serializers.UUIDField(required=False, allow_null=True)
    media_key = serializers.CharField(required=False, allow_null=True)
    confirm = serializers.BooleanField(required=False)
    preview_digest = serializers.CharField(required=False)
    replay_id = serializers.UUIDField(required=False)


class EnvHubEvidenceFindingSerializer(serializers.Serializer):
    path = serializers.CharField()
    rule = serializers.CharField()


class EnvHubEvidenceResponseSerializer(serializers.Serializer):
    """The fields present depend on the action."""

    action = serializers.ChoiceField(choices=_ACTION_CHOICES)
    eval_card = EnvHubPublicEvalCardSerializer(required=False)
    card_id = serializers.UUIDField(required=False)
    replay = EnvHubPublicReplaySerializer(required=False)
    replay_id = serializers.UUIDField(required=False)
    withdrawn_at = serializers.CharField(required=False, allow_null=True)
    version_id = serializers.UUIDField(required=False)
    session_id = serializers.UUIDField(required=False)
    task_id = serializers.CharField(required=False)
    outcome = serializers.CharField(required=False, allow_blank=True)
    reward = serializers.FloatField(required=False, allow_null=True)
    preview = serializers.DictField(child=JsonValueField(), required=False)
    preview_digest = serializers.CharField(required=False)
    findings = EnvHubEvidenceFindingSerializer(many=True, required=False)
    can_publish = serializers.BooleanField(required=False)
    has_media = serializers.BooleanField(required=False)

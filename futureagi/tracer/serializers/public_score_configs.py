"""Contracts of the public score config routes (``score-configs``).

A score config is an annotation label: the name, type, settings and
description the scores of that label refer to. ``settings`` is returned as the
label stores it, and the write is checked by the same serializer and model
rules the app's ``annotations-labels`` route uses.
"""

from rest_framework import serializers

from model_hub.models.choices import AnnotationTypeChoices
from tfc.utils.api_serializers import StrictInputSerializer

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
LABEL_TYPES = [choice.value for choice in AnnotationTypeChoices]


class PublicScoreConfigListQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_LIMIT,
        default=DEFAULT_LIMIT,
        help_text=f"Rows per page (1 to {MAX_LIMIT}).",
    )
    cursor = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=8192,
        help_text="The next_cursor of the previous page of the same query.",
    )
    type = serializers.ChoiceField(
        choices=LABEL_TYPES, required=False, help_text="Only labels of this type."
    )


class PublicScoreConfigDetailQuerySerializer(StrictInputSerializer):
    """The detail route takes no parameters."""


class PublicScoreConfigWriteSerializer(StrictInputSerializer):
    """The fields of a new label; the label's own checks run on save."""

    name = serializers.CharField(max_length=255)
    type = serializers.ChoiceField(choices=LABEL_TYPES)
    settings = serializers.DictField(
        required=False,
        help_text="Type-specific settings: categories, min/max, stars, text limits.",
    )
    description = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    allow_notes = serializers.BooleanField(required=False)
    project = serializers.UUIDField(
        required=False, help_text="Limit the label to one project of the caller."
    )


class PublicScoreConfigSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.ChoiceField(choices=LABEL_TYPES)
    description = serializers.CharField(allow_null=True)
    settings = serializers.DictField()
    allow_notes = serializers.BooleanField()
    project_id = serializers.UUIDField(allow_null=True)
    created_at = serializers.DateTimeField()


class PublicScoreConfigListResponseSerializer(serializers.Serializer):
    data = PublicScoreConfigSerializer(many=True)  # type: ignore[assignment]  # shadows Serializer.data
    next_cursor = serializers.CharField(allow_null=True)
    has_more = serializers.BooleanField()


class PublicScoreConfigResponseSerializer(serializers.Serializer):
    data = PublicScoreConfigSerializer()  # type: ignore[assignment]  # shadows Serializer.data

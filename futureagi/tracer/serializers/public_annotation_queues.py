"""Contracts of the public annotation queue routes (``/tracer/public/v1/``)."""

import uuid
from typing import Any, cast

from django.conf import settings
from rest_framework import serializers

from model_hub.models.choices import AnnotationQueueStatusChoices, QueueItemStatus
from tfc.utils.api_serializers import StrictInputSerializer

OBJECT_TYPES = ("trace", "span", "session")
MAX_ADD_ITEMS = 500
# A span id is free text up to the span model's id length; trace and session
# ids are UUIDs.
MAX_OBJECT_ID_CHARS = 255
UUID_OBJECT_TYPES = ("trace", "session")
DEFAULT_QUEUE_LIMIT = 50
MAX_QUEUE_LIMIT = 100
ITEM_STATUSES = [status.value for status in QueueItemStatus]
QUEUE_STATUSES = [status.value for status in AnnotationQueueStatusChoices]


class _PagedQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_QUEUE_LIMIT,
        default=DEFAULT_QUEUE_LIMIT,
        help_text=f"Rows per page (1 to {MAX_QUEUE_LIMIT}).",
    )
    cursor = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=4096,
        help_text="The next_cursor of the previous page.",
    )


class PublicAnnotationQueueListQuerySerializer(_PagedQuerySerializer):
    pass


class PublicQueueItemListQuerySerializer(_PagedQuerySerializer):
    status = serializers.ChoiceField(
        choices=ITEM_STATUSES,
        required=False,
        help_text="Only items in this status.",
    )


class PublicQueueItemCountsSerializer(serializers.Serializer):
    pending = serializers.IntegerField()
    in_progress = serializers.IntegerField()
    completed = serializers.IntegerField()
    skipped = serializers.IntegerField()


class PublicAnnotationQueueSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(choices=QUEUE_STATUSES)
    item_counts = PublicQueueItemCountsSerializer()
    created_at = serializers.DateTimeField()


class PublicQueueItemSerializer(serializers.Serializer):
    id = serializers.CharField()
    object_type = serializers.ChoiceField(choices=OBJECT_TYPES)
    object_id = serializers.CharField()
    status = serializers.ChoiceField(choices=ITEM_STATUSES)
    created_at = serializers.DateTimeField()


class _PageFields(serializers.Serializer):
    next_cursor = serializers.CharField(
        allow_null=True, help_text="Pass as cursor= to fetch the next page."
    )
    has_more = serializers.BooleanField()


class PublicAnnotationQueueListResponseSerializer(_PageFields):
    data = PublicAnnotationQueueSerializer(many=True)  # type: ignore[assignment]  # shadows Serializer.data


class PublicQueueItemListResponseSerializer(_PageFields):
    data = PublicQueueItemSerializer(many=True)  # type: ignore[assignment]  # shadows Serializer.data


def add_items_cap() -> int:
    """Most objects one add takes: the app's sync cap, never over 500."""
    return min(
        MAX_ADD_ITEMS, int(cast(Any, settings).ANNOTATION_QUEUE_ADD_ITEMS_SYNC_MAX)
    )


class PublicQueueItemRefSerializer(StrictInputSerializer):
    object_type = serializers.ChoiceField(choices=OBJECT_TYPES)
    object_id = serializers.CharField(
        max_length=MAX_OBJECT_ID_CHARS,
        help_text="A trace or session UUID, or a span id.",
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs["object_type"] in UUID_OBJECT_TYPES:
            try:
                attrs["object_id"] = str(uuid.UUID(attrs["object_id"]))
            except ValueError as exc:
                raise serializers.ValidationError(
                    {"object_id": f"A {attrs['object_type']} id is a UUID."}
                ) from exc
        return attrs


class PublicQueueItemsAddRequestSerializer(StrictInputSerializer):
    items = serializers.ListField(
        child=PublicQueueItemRefSerializer(),
        min_length=1,
        max_length=MAX_ADD_ITEMS,
        help_text=(
            f"Objects of the project to queue (1 to {MAX_ADD_ITEMS}, or the "
            "deployment's lower add limit)."
        ),
    )

    def validate_items(self, value):
        cap = add_items_cap()
        if len(value) > cap:
            raise serializers.ValidationError(
                f"Send at most {cap} items in one request."
            )
        return value


class PublicQueueItemUnavailableSerializer(serializers.Serializer):
    object_type = serializers.ChoiceField(choices=OBJECT_TYPES)
    object_id = serializers.CharField()
    reason = serializers.CharField()


class PublicQueueItemsAddResponseSerializer(serializers.Serializer):
    added = serializers.IntegerField(help_text="Items newly queued.")
    unchanged = serializers.IntegerField(help_text="Objects already in the queue.")
    not_found = PublicQueueItemRefSerializer(
        many=True,
        help_text="Objects that are not in this project; none of them was added.",
    )
    unavailable = PublicQueueItemUnavailableSerializer(
        many=True,
        help_text="Objects that exist but cannot be queued yet, and why.",
    )


class PublicQueueItemCompleteRequestSerializer(StrictInputSerializer):
    """No body fields: completing takes nothing from the caller, and any field is
    refused."""


class PublicQueueItemCompleteResponseSerializer(serializers.Serializer):
    id = serializers.CharField()
    status = serializers.ChoiceField(choices=ITEM_STATUSES)
    review_status = serializers.CharField(allow_null=True)

"""Request and response shapes of the Topic column and the topic filter on
the Sessions and Trace lists.

- E36 POST /tracer/topics/assignments/lookup/: each listed unit's topic per
  lens, for the Topic column's cells.
- E58: the session, trace and voice call list query serializers with the
  optional ``topic=<lens>:<topic_uuid>`` parameter. The list serializers reject
  unknown fields (a read POST always does), so the parameter is declared
  here, in subclasses that keep every other field as it is.
"""

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.serializers.trace import (
    TraceExportQuerySerializer,
    TraceListQuerySerializer,
    TraceObserveListQuerySerializer,
    TraceVoiceCallListQuerySerializer,
)
from tracer.serializers.trace_session import (
    TraceSessionExportQuerySerializer,
    TraceSessionListQuerySerializer,
)

MAX_LOOKUP_UNITS = 500
UNIT_ID_CHARS = 128
LENS_CHARS = 64
MAX_LOOKUP_LENSES = 20
TOPIC_PARAM_CHARS = 128
TOPIC_PARAM_HELP = (
    "A topic from Insights › Topics as <lens>:<topic id>: the list shows that "
    "topic's newest 10,000 units in its window."
)


class TopicAssignmentsLookupRequestSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    unit_ids = serializers.ListField(
        child=serializers.CharField(max_length=UNIT_ID_CHARS),
        min_length=1,
        max_length=MAX_LOOKUP_UNITS,
    )
    lenses = serializers.ListField(
        child=serializers.CharField(max_length=LENS_CHARS),
        max_length=MAX_LOOKUP_LENSES,
        required=False,
        allow_null=True,
    )


class TopicUnitTopicSerializer(serializers.Serializer):
    lens = serializers.CharField()
    topic_id = serializers.UUIDField(allow_null=True)
    name = serializers.CharField()
    status = serializers.CharField()
    sorting = serializers.BooleanField()


class TopicAssignmentsLookupResultSerializer(serializers.Serializer):
    topics = serializers.DictField(
        child=serializers.ListField(child=TopicUnitTopicSerializer())
    )


class TopicAssignmentsLookupResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicAssignmentsLookupResultSerializer()


def _topic_field():
    return serializers.CharField(
        max_length=TOPIC_PARAM_CHARS,
        required=False,
        allow_blank=True,
        help_text=TOPIC_PARAM_HELP,
    )


class TraceSessionListTopicQuerySerializer(TraceSessionListQuerySerializer):
    topic = _topic_field()


class TraceSessionExportTopicQuerySerializer(TraceSessionExportQuerySerializer):
    """The session CSV export; its list call does the narrowing."""

    topic = _topic_field()


class TraceObserveListTopicQuerySerializer(TraceObserveListQuerySerializer):
    topic = _topic_field()


class TraceListTopicQuerySerializer(TraceListQuerySerializer):
    topic = _topic_field()


class TraceVoiceCallListTopicQuerySerializer(TraceVoiceCallListQuerySerializer):
    """A voice project's call list (its Trace tab), narrowed to a topic's
    calls as the trace list is."""

    topic = _topic_field()


class TraceExportTopicQuerySerializer(TraceExportQuerySerializer):
    """The Trace tab CSV export (traces or voice calls); its list call does
    the narrowing."""

    topic = _topic_field()


class TopicFilterUnitLabelSerializer(serializers.Serializer):
    one = serializers.CharField()
    many = serializers.CharField()  # type: ignore[assignment]  # the API field is named many, as BaseSerializer's own


class TopicFilterMetaSerializer(serializers.Serializer):
    """``result.metadata.topic_filter`` of a list read with a topic (docs)."""

    topic_id = serializers.UUIDField()
    lens = serializers.CharField()
    name = serializers.CharField()
    matched = serializers.IntegerField(min_value=0)
    truncated = serializers.BooleanField()
    sorting = serializers.BooleanField()
    share = serializers.FloatField(allow_null=True)
    total_sorted = serializers.IntegerField(min_value=0)
    unit_label = TopicFilterUnitLabelSerializer()
    # How many of the topic's newest units the list holds, when it has more.
    cap = serializers.IntegerField(min_value=1, required=False)

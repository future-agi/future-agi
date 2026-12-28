"""Request and response shapes of what people say of a unit's reading.

GET  /tracer/topics/verdicts/
POST /tracer/topics/verdicts/
"""

from rest_framework import serializers

from tracer.models.topics import ReadingVerdict

# The words a person can say; "wrong" may say more (nothing_broke or turn).
WORDS = tuple(ReadingVerdict.values)
MAX_TURN = 100_000


class TopicVerdictPersonSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


class TopicVerdictSerializer(serializers.Serializer):
    """One person's word on a unit's reading."""

    verdict = serializers.ChoiceField(choices=WORDS)
    # With "wrong": nothing broke in the conversation, or the turn, by the
    # reading's own count, where it really broke.
    nothing_broke = serializers.BooleanField()
    turn = serializers.IntegerField(allow_null=True)
    # Null for somebody whose account is gone.
    by = TopicVerdictPersonSerializer(allow_null=True)
    # Whether it is the asking person's own.
    mine = serializers.BooleanField()
    at = serializers.CharField()


class TopicVerdictsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    unit_id = serializers.CharField(max_length=128)
    lens = serializers.CharField(max_length=64)


class TopicVerdictRequestSerializer(TopicVerdictsQuerySerializer):
    # The read_at of the reading the person has before them, as it was sent.
    read_at = serializers.DateTimeField()
    # What the reading is, or null to take back what one said before.
    verdict = serializers.ChoiceField(choices=WORDS, allow_null=True)
    nothing_broke = serializers.BooleanField(default=False)
    turn = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=MAX_TURN
    )

    def validate(self, attrs):
        attrs.setdefault("turn", None)
        placed = attrs["nothing_broke"] or attrs["turn"] is not None
        if placed and attrs["verdict"] != ReadingVerdict.WRONG:
            raise serializers.ValidationError(
                "Only a wrong reading can say that nothing broke, or where."
            )
        if attrs["nothing_broke"] and attrs["turn"] is not None:
            raise serializers.ValidationError(
                "Say that nothing broke or in which turn it did, not both."
            )
        return attrs


class TopicVerdictsSerializer(serializers.Serializer):
    unit_id = serializers.CharField()
    lens = serializers.CharField()
    # The reading they are of.
    read_at = serializers.CharField()
    # The newest word first.
    verdicts = TopicVerdictSerializer(many=True)


class TopicVerdictsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicVerdictsSerializer()

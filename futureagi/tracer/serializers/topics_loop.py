"""Request and response shapes of GET /tracer/topics/<topic_id>/loop/: what
Close the loop made for a topic; and the topic a dataset or an evidence import
is made from, as their create requests name it."""

from rest_framework import serializers

FILTER_WORDS = 300


class TopicSourceSerializer(serializers.Serializer):
    """The topic something is made from, so it is found again by its id."""

    topic_id = serializers.UUIDField(help_text="The topic, of the same project.")
    filters = serializers.CharField(
        max_length=FILTER_WORDS,
        required=False,
        allow_blank=True,
        default="",
        help_text="What the topic page was narrowed to, in words; blank for the "
        "whole topic.",
    )


class TopicLoopQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()


class TopicLoopEvalSerializer(serializers.Serializer):
    # The live task that asks every new session the topic's question.
    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)
    status = serializers.CharField()
    question = serializers.CharField(allow_blank=True)
    # The run of that question on the topic that still answers, or null.
    run_id = serializers.UUIDField(allow_null=True)
    # Whether the question was asked of another topic too.
    shared = serializers.BooleanField()
    created_at = serializers.DateTimeField()


class TopicLoopDatasetSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    rows = serializers.IntegerField()
    expected_rows = serializers.IntegerField()
    # Whether more rows are on their way.
    filling = serializers.BooleanField()
    # What the page was narrowed to when it was built, or "".
    filters = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()


class TopicLoopTestsSerializer(serializers.Serializer):
    environment_id = serializers.UUIDField()
    environment_name = serializers.CharField()
    # The newest hand-over to that environment, where its drafts are reviewed.
    import_id = serializers.UUIDField()
    # How many of the topic's sessions were sent there, and what became of
    # them: not drafted yet, being drafted, waiting for a review, tests there
    # now, or a repeat of one that is. The rest were left out.
    sent = serializers.IntegerField()
    waiting = serializers.IntegerField()
    drafting = serializers.IntegerField()
    to_review = serializers.IntegerField()
    added = serializers.IntegerField()
    repeated = serializers.IntegerField()
    created_at = serializers.DateTimeField()


class TopicLoopSerializer(serializers.Serializer):
    eval = TopicLoopEvalSerializer(allow_null=True)
    dataset = TopicLoopDatasetSerializer(allow_null=True)
    tests = TopicLoopTestsSerializer(many=True)


class TopicLoopResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicLoopSerializer()


__all__ = [
    "TopicLoopQuerySerializer",
    "TopicLoopResponseSerializer",
    "TopicSourceSerializer",
]

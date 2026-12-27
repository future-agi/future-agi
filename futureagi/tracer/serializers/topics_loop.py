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


class TopicMakerSerializer(serializers.Serializer):
    """Who made a thing that can be undone from the topic's page."""

    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)


class TopicLoopEvalSerializer(serializers.Serializer):
    # The live task that asks new sessions the topic's question.
    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)
    status = serializers.CharField()
    question = serializers.CharField(allow_blank=True)
    # How many of the new sessions it answers, in percent; null where a
    # sampling rule set in Tasks picks them.
    sampling_rate = serializers.FloatField(allow_null=True)
    # The run of that question on the topic that still answers, or null.
    run_id = serializers.UUIDField(allow_null=True)
    # The run that holds the topic's answers in Ask, or null when it is gone.
    answers_id = serializers.UUIDField(allow_null=True)
    # Whether the question was asked of another topic too.
    shared = serializers.BooleanField()
    # What the live task gave to new sessions, which goes when it is deleted:
    # how many answers, and how many Error Feed issues close with them, the
    # first of those by name.
    answers = serializers.IntegerField()
    issues = serializers.ListField(child=serializers.CharField())
    issue_count = serializers.IntegerField()
    made_by = TopicMakerSerializer(allow_null=True)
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
    made_by = TopicMakerSerializer(allow_null=True)
    created_at = serializers.DateTimeField()


class TopicLoopEpochSerializer(serializers.Serializer):
    # running; won (it found a fix); no_fix; ended (it stopped before it could
    # tell).
    state = serializers.ChoiceField(choices=("running", "won", "no_fix", "ended"))
    # Null until its first measuring run is through.
    fix_run_id = serializers.UUIDField(allow_null=True)
    # The hand-over it was started from, whose review shows how it stands.
    import_id = serializers.UUIDField()


class TopicLoopTestsSerializer(serializers.Serializer):
    environment_id = serializers.UUIDField()
    environment_name = serializers.CharField()
    # The hand-over whose drafts wait for a review there, else the newest.
    import_id = serializers.UUIDField()
    # How many of the topic's sessions were sent there, each counted once.
    sent = serializers.IntegerField()
    # The tests and drafts those are now, by how far along they are: not
    # drafted yet, being drafted, waiting for a review, added but not saved in
    # the environment (no run takes them), or tests there. Sessions of one
    # conversation share one, so there can be fewer than sessions.
    waiting = serializers.IntegerField()
    drafting = serializers.IntegerField()
    to_review = serializers.IntegerField()
    to_save = serializers.IntegerField()
    added = serializers.IntegerField()
    # Tests archived there since: no run takes them, until they are restored.
    archived = serializers.IntegerField()
    # The sessions sent that are in one of these, and those left out.
    held_ids = serializers.ListField(child=serializers.CharField())
    left_ids = serializers.ListField(child=serializers.CharField())
    # The newest Epoch run on them, or null.
    epoch = TopicLoopEpochSerializer(allow_null=True)
    created_at = serializers.DateTimeField()


class TopicLoopSharedSerializer(serializers.Serializer):
    environment_id = serializers.UUIDField()
    environment_name = serializers.CharField()
    # The topic's sessions that went wrong and are there through another topic
    # or a pick in Observe, and how many of them are tests rather than drafts.
    session_ids = serializers.ListField(child=serializers.CharField())
    # More such sessions, whose test was archived there.
    archived_ids = serializers.ListField(child=serializers.CharField())
    tests = serializers.IntegerField()
    # Whether those tests stand for the topic's own: as many as its step sends
    # at once, or half of all its sessions that went wrong.
    covers = serializers.BooleanField()


class TopicLoopSerializer(serializers.Serializer):
    eval = TopicLoopEvalSerializer(allow_null=True)
    dataset = TopicLoopDatasetSerializer(allow_null=True)
    tests = TopicLoopTestsSerializer(many=True)
    # An environment takes no session twice, so these can't be sent again.
    shared = TopicLoopSharedSerializer(many=True)


class TopicLoopResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicLoopSerializer()


__all__ = [
    "TopicLoopQuerySerializer",
    "TopicLoopResponseSerializer",
    "TopicMakerSerializer",
    "TopicSourceSerializer",
]

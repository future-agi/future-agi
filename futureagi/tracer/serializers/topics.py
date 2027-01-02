"""Request and response shapes of the Topics API."""

import math
import re

from rest_framework import serializers

from tracer.models.topics import TopicConfigStatus, TopicEditOp
from tracer.serializers.filters import SessionFilterListField

# The lenses every project has, in the order they are shown.
BUILTIN_LENSES = {
    "want": "What users want",
    "short": "Where AI falls short",
    "feel": "How users feel",
}
# The names the built-in lenses had before, which a page opened before the
# rename still sends back with a save.
_FORMER_BUILTIN_NAMES = {
    "short": "Where it falls short",
    "feel": "How it feels",
}
LENS_MODES = ("auto", "list")
MAX_LENSES = 8
MAX_LENS_LABELS = 20
# How long a session stays quiet before it is read: a minute to a day.
MIN_READINESS_S = 60
MAX_READINESS_S = 86400
_LENS_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
# The sessions a setup preview reads, at most.
SETUP_SAMPLE_SIZE = 500
PREVIEW_STATUSES = ("running", "done", "failed")
# The sessions a new lens is tried on.
LENS_PREVIEW_SAMPLE = 5
MAX_LENS_PREVIEW_SAMPLE = 10
# The changes a person makes to a lens's topics. Accepting or ignoring a
# possible new topic is the review's.
EDIT_OPS = ("rename", "hide", "unhide", "merge", "split", "add", "move_session")
REVIEW_ACTIONS = ("accept", "merge", "ignore")
TRACK_KINDS = ("insights", "ask")
MAX_TOPIC_IDS = 50
# What a new lens or a tracked topic is doing once saved.
SORTING = ("sorting",)


def custom_lens_answers(attrs) -> dict:
    """The question, mode and labels of a project's own lens, checked: a
    ``list`` lens answers with one of its labels, an ``auto`` lens names its
    own topics."""
    question = (attrs.get("question") or "").strip()
    if not question:
        raise serializers.ValidationError(
            {"question": "Ask the question the lens answers."}
        )
    mode = attrs.get("mode") or "auto"
    labels = [label.strip() for label in attrs.get("labels") or []]
    if mode == "list":
        if not labels or not all(labels):
            raise serializers.ValidationError(
                {"labels": "A list lens needs its labels."}
            )
        if len(set(labels)) != len(labels):
            raise serializers.ValidationError({"labels": "Each label can appear once."})
    elif labels:
        raise serializers.ValidationError({"labels": "Only a list lens has labels."})
    return {"question": question, "mode": mode, "labels": labels}


def _storable(value) -> bool:
    """Whether Postgres can keep the value in a JSON column: valid text
    without the null character and finite numbers, in every key and value."""
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return "\x00" not in value
    if isinstance(value, dict):
        return all(_storable(key) and _storable(item) for key, item in value.items())
    if isinstance(value, list | tuple):
        return all(_storable(item) for item in value)
    return True


class TopicConfigQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()


class TopicLensInputSerializer(serializers.Serializer):
    """A built-in lens by its id, or a custom lens with its own question.

    A custom lens in ``list`` mode answers with one of its labels; in
    ``auto`` mode it names its own topics.
    """

    id = serializers.CharField(max_length=64)
    name = serializers.CharField(max_length=80, required=False, allow_blank=True)
    builtin = serializers.BooleanField(required=False)
    question = serializers.CharField(max_length=500, required=False, allow_blank=True)
    mode = serializers.ChoiceField(choices=LENS_MODES, required=False)
    labels = serializers.ListField(
        child=serializers.CharField(max_length=60),
        required=False,
        max_length=MAX_LENS_LABELS,
    )

    def validate(self, attrs):
        lens_id = attrs["id"]
        if lens_id in BUILTIN_LENSES:
            # A built-in lens is accepted as GET shows it, never with its own
            # name, question or labels.
            name = (attrs.get("name") or "").strip()
            names = {"", BUILTIN_LENSES[lens_id], _FORMER_BUILTIN_NAMES.get(lens_id)}
            if (
                attrs.get("builtin") is False
                or name not in names
                or (attrs.get("question") or "").strip()
                or attrs.get("mode", "auto") != "auto"
                or attrs.get("labels")
            ):
                raise serializers.ValidationError(
                    {"id": f"“{lens_id}” is a built-in lens."}
                )
            return {"id": lens_id}
        if attrs.get("builtin"):
            raise serializers.ValidationError(
                {"builtin": "Only want, short and feel are built in."}
            )
        if not _LENS_ID.match(lens_id):
            raise serializers.ValidationError(
                {"id": "Use lowercase letters, digits, - and _."}
            )
        name = (attrs.get("name") or "").strip()
        if not name:
            raise serializers.ValidationError({"name": "Name the lens."})
        return {"id": lens_id, "name": name, **custom_lens_answers(attrs)}


class TopicConfigUpdateSerializer(serializers.Serializer):
    """The settings a PUT may change. Fields left out keep their value."""

    project_id = serializers.UUIDField()
    # Accepted only to refuse a change: Topics is not turned on here.
    enabled = serializers.BooleanField(required=False)
    status = serializers.ChoiceField(choices=TopicConfigStatus.choices, required=False)
    lenses = TopicLensInputSerializer(  # type: ignore[call-arg]  # DRF passes min_length and max_length to the list a many serializer makes; the stubs omit them
        many=True, required=False, min_length=1, max_length=MAX_LENSES
    )
    coverage_rate = serializers.FloatField(required=False, min_value=0.0, max_value=1.0)
    readiness_s = serializers.IntegerField(
        required=False, min_value=MIN_READINESS_S, max_value=MAX_READINESS_S
    )
    # The sessions to sort, in the session list's filter format. Metric
    # fields need a project to be checked against, so they are refused here,
    # as in a report's scope.
    scope_filters = SessionFilterListField(required=False)
    redact_pii = serializers.BooleanField(required=False)
    # Empty: names follow the language of the sessions.
    naming_language = serializers.CharField(
        max_length=32, required=False, allow_blank=True
    )

    def validate_coverage_rate(self, value):
        if not math.isfinite(value):
            raise serializers.ValidationError("Must be a number from 0 to 1.")
        return value

    def validate_scope_filters(self, value):
        if not _storable(value):
            raise serializers.ValidationError(
                "Filters must hold valid text and finite numbers."
            )
        return value

    def validate_lenses(self, value):
        ids = [lens["id"] for lens in value]
        if len(set(ids)) != len(ids):
            raise serializers.ValidationError("Each lens can appear once.")
        return value

    def validate_naming_language(self, value):
        return value.strip()


class TopicLensSerializer(serializers.Serializer):
    class Meta:
        ref_name = "TopicsTopicLens"

    id = serializers.CharField()
    name = serializers.CharField()
    builtin = serializers.BooleanField()
    question = serializers.CharField(allow_blank=True)
    mode = serializers.ChoiceField(choices=LENS_MODES)
    labels = serializers.ListField(child=serializers.CharField())


class TopicCoverageSerializer(serializers.Serializer):
    sessions_total = serializers.IntegerField(allow_null=True)
    sessions_sorted = serializers.IntegerField(allow_null=True)
    last_sorted_at = serializers.DateTimeField(allow_null=True)


class TopicCreditsSerializer(serializers.Serializer):
    per_1k_sessions = serializers.FloatField(allow_null=True)
    month_to_date = serializers.FloatField(allow_null=True)


class TopicConfigSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    enabled = serializers.BooleanField()
    status = serializers.ChoiceField(choices=TopicConfigStatus.choices)
    lenses = TopicLensSerializer(many=True)
    coverage_rate = serializers.FloatField()
    readiness_s = serializers.IntegerField()
    redact_pii = serializers.BooleanField()
    scope_filters = SessionFilterListField()
    naming_language = serializers.CharField(allow_blank=True)
    # Counts of sorted sessions; null until Topics stores them.
    coverage = TopicCoverageSerializer()
    # The newest taxonomy version of each lens that has one.
    taxonomy_versions = serializers.DictField(child=serializers.IntegerField())
    # Possible new topics waiting for a decision.
    review_count = serializers.IntegerField()
    # Null until Topics is priced.
    credits = TopicCreditsSerializer()


class TopicConfigResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicConfigSerializer()


# ─── Setup preview ───────────────────────────────────────────────────────────
class TopicSetupPreviewRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # The sessions to read; the saved scope when left out. Without a date
    # filter the last 30 days are read.
    scope_filters = SessionFilterListField(required=False)
    sample_size = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=SETUP_SAMPLE_SIZE,
        default=SETUP_SAMPLE_SIZE,
    )


class TopicSetupPreviewStartedSerializer(serializers.Serializer):
    preview_id = serializers.UUIDField()


class TopicSetupPreviewStartedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSetupPreviewStartedSerializer()


class TopicPreviewTopicSerializer(serializers.Serializer):
    lens = serializers.CharField()
    name = serializers.CharField()
    sessions = serializers.IntegerField()
    # Sessions per outcome.
    outcomes = serializers.DictField(child=serializers.IntegerField())


class TopicEstimateSerializer(serializers.Serializer):
    sessions_per_month = serializers.IntegerField(allow_null=True)
    # Null until Topics is priced.
    credits_per_month = serializers.FloatField(allow_null=True)


class TopicSetupPreviewSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=PREVIEW_STATUSES)
    # Sessions in the scope, and how many of them were read; null while
    # running.
    population = serializers.IntegerField(allow_null=True)
    sampled = serializers.IntegerField(allow_null=True)
    topics = TopicPreviewTopicSerializer(many=True)
    estimate = TopicEstimateSerializer()
    # Why a failed preview stopped; blank otherwise.
    error = serializers.CharField(allow_blank=True)


class TopicSetupPreviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSetupPreviewSerializer()


# ─── Edits ───────────────────────────────────────────────────────────────────
class TopicLensQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64)


class TopicEditRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64)
    op = serializers.ChoiceField(choices=EDIT_OPS)
    topic_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        max_length=MAX_TOPIC_IDS,
        default=list,
    )
    name = serializers.CharField(
        max_length=255, required=False, allow_null=True, allow_blank=True
    )
    description = serializers.CharField(
        max_length=2000, required=False, allow_null=True, allow_blank=True
    )
    examples = serializers.ListField(
        child=serializers.CharField(max_length=500),
        required=False,
        max_length=20,
        default=list,
    )
    session_id = serializers.CharField(
        max_length=255, required=False, allow_null=True, allow_blank=True
    )
    into = serializers.UUIDField(required=False, allow_null=True)

    def validate(self, attrs):
        op = attrs["op"]
        ids = attrs.get("topic_ids") or []
        if len(set(ids)) != len(ids):
            raise serializers.ValidationError(
                {"topic_ids": "Each topic can appear once."}
            )
        if op == "rename":
            if len(ids) != 1:
                raise serializers.ValidationError(
                    {"topic_ids": "Rename one topic at a time."}
                )
            if not (attrs.get("name") or "").strip():
                raise serializers.ValidationError({"name": "Name the topic."})
        elif op in ("hide", "unhide", "merge") and not ids:
            raise serializers.ValidationError({"topic_ids": "Choose the topics."})
        if op == "merge":
            if not attrs.get("into"):
                raise serializers.ValidationError(
                    {"into": "Choose the topic to merge into."}
                )
            if attrs["into"] in ids:
                raise serializers.ValidationError(
                    {"into": "A topic can't be merged into itself."}
                )
        return attrs


class TopicActorSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


class TopicEditItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    op = serializers.ChoiceField(choices=TopicEditOp.choices)
    payload = serializers.DictField()
    actor = TopicActorSerializer(allow_null=True)
    at = serializers.DateTimeField()
    taxonomy_version = serializers.IntegerField(allow_null=True)


class TopicHiddenItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class TopicFirstListSerializer(serializers.Serializer):
    """The lens's first topic list, the one Topics made when it was set up:
    the history's first entry."""

    version = serializers.IntegerField()
    at = serializers.DateTimeField(allow_null=True)
    # The topics it found, and the units it read them in ("sessions").
    topics = serializers.IntegerField()
    units = serializers.CharField()


class TopicEditsSerializer(serializers.Serializer):
    # The lens's newest taxonomy version; 0 before the first.
    version = serializers.IntegerField()
    # When the newest version was made (null when unknown).
    current_at = serializers.DateTimeField(allow_null=True, required=False)
    first = TopicFirstListSerializer(allow_null=True, required=False)
    edits = TopicEditItemSerializer(many=True)
    # The lens's hidden topics, by name, so Edit topics can show them again.
    hidden = TopicHiddenItemSerializer(many=True, required=False)


class TopicEditsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicEditsSerializer()


class TopicEditResultSerializer(serializers.Serializer):
    edit_id = serializers.UUIDField()
    taxonomy_version = serializers.IntegerField()
    # "queued" when sessions are sorted again for the change.
    resort = serializers.ChoiceField(choices=("none", "queued"))


class TopicEditResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicEditResultSerializer()


# ─── Review ──────────────────────────────────────────────────────────────────
class TopicReviewQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # Every lens when left out.
    lens = serializers.CharField(max_length=64, required=False)


class TopicQuoteSerializer(serializers.Serializer):
    quote = serializers.CharField(allow_blank=True)
    session_id = serializers.CharField(allow_blank=True)


class TopicMergeSuggestionSerializer(serializers.Serializer):
    topic_id = serializers.UUIDField()
    name = serializers.CharField()


class TopicReviewItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    lens = serializers.CharField()
    name = serializers.CharField()
    sessions = serializers.IntegerField()
    first_seen = serializers.DateTimeField(allow_null=True)
    # Sessions per day, oldest first.
    daily = serializers.ListField(child=serializers.IntegerField())
    quotes = TopicQuoteSerializer(many=True)
    merge_suggestion = TopicMergeSuggestionSerializer(allow_null=True)


class TopicReviewListSerializer(serializers.Serializer):
    items = TopicReviewItemSerializer(many=True)


class TopicReviewListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicReviewListSerializer()


class TopicReviewDecisionRequestSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=REVIEW_ACTIONS)
    # The topic to merge into.
    into = serializers.UUIDField(required=False, allow_null=True)
    # The accepted topic's name; the proposed one when left out.
    name = serializers.CharField(
        max_length=255, required=False, allow_null=True, allow_blank=True
    )

    def validate(self, attrs):
        if attrs["action"] == "merge" and not attrs.get("into"):
            raise serializers.ValidationError(
                {"into": "Choose the topic to merge into."}
            )
        return attrs


class TopicReviewDecisionSerializer(serializers.Serializer):
    # The accepted topic, or the one merged into; null when ignored.
    topic_id = serializers.UUIDField(allow_null=True)
    taxonomy_version = serializers.IntegerField()


class TopicReviewDecisionResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicReviewDecisionSerializer()


# ─── Track ───────────────────────────────────────────────────────────────────
class TopicTrackSourceSerializer(serializers.Serializer):
    """Where a tracked topic comes from: a category of an Insights report's
    run, or an answer to an Ask question."""

    kind = serializers.ChoiceField(choices=TRACK_KINDS)
    config_id = serializers.UUIDField()
    run_id = serializers.UUIDField(required=False)
    category_id = serializers.CharField(max_length=64, required=False)
    task_id = serializers.UUIDField(required=False)
    answer = serializers.CharField(max_length=255, required=False)

    def validate(self, attrs):
        if attrs["kind"] == "insights":
            needs = ("run_id", "category_id")
        else:
            needs = ("task_id", "answer")
        required = "This field is required."
        missing = {key: required for key in needs if not attrs.get(key)}
        if missing:
            raise serializers.ValidationError(missing)
        return {key: attrs[key] for key in ("kind", "config_id", *needs)}


class TopicTrackRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64)
    name = serializers.CharField(max_length=255)
    description = serializers.CharField(
        max_length=2000, required=False, allow_blank=True, default=""
    )

    def get_fields(self):
        # "from" is a Python keyword, so it can't be declared on the class.
        fields = super().get_fields()
        fields["from"] = TopicTrackSourceSerializer()
        return fields

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Name the topic.")
        return value


class TopicTrackResultSerializer(serializers.Serializer):
    topic_id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=SORTING)
    # The source was tracked before: its topic is returned.
    already_exists = serializers.BooleanField()


class TopicTrackResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicTrackResultSerializer()


# ─── Lenses ──────────────────────────────────────────────────────────────────
class TopicLensCreateRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    name = serializers.CharField(max_length=80)
    question = serializers.CharField(max_length=500)
    mode = serializers.ChoiceField(choices=LENS_MODES, required=False, default="auto")
    labels = serializers.ListField(
        child=serializers.CharField(max_length=60),
        required=False,
        max_length=MAX_LENS_LABELS,
    )

    def validate(self, attrs):
        name = attrs["name"].strip()
        if not name:
            raise serializers.ValidationError({"name": "Name the lens."})
        return {
            "project_id": attrs["project_id"],
            "name": name,
            **custom_lens_answers(attrs),
        }


class TopicLensCreatedSerializer(serializers.Serializer):
    lens_id = serializers.CharField()
    status = serializers.ChoiceField(choices=SORTING)
    # Null until Topics is priced.
    estimate = TopicEstimateSerializer(allow_null=True)


class TopicLensCreatedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicLensCreatedSerializer()


class TopicLensPreviewRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    question = serializers.CharField(max_length=500)
    mode = serializers.ChoiceField(choices=LENS_MODES, required=False, default="auto")
    labels = serializers.ListField(
        child=serializers.CharField(max_length=60),
        required=False,
        max_length=MAX_LENS_LABELS,
    )
    sample_size = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=MAX_LENS_PREVIEW_SAMPLE,
        default=LENS_PREVIEW_SAMPLE,
    )
    # The grouping preview (E32) the examples come from: units it put in
    # its groups, read with no model. Without one, a few units are read
    # through the grouping with the model.
    preview_id = serializers.UUIDField(required=False, allow_null=True)
    # Which examples: 0 the first, 1 the next ones ("More examples").
    page = serializers.IntegerField(required=False, min_value=0, default=0)

    def validate(self, attrs):
        result = {
            "project_id": attrs["project_id"],
            "sample_size": attrs["sample_size"],
            **custom_lens_answers(attrs),
        }
        if attrs.get("preview_id"):
            result["preview_id"] = str(attrs["preview_id"])
            result["page"] = attrs.get("page") or 0
        return result


class TopicLensPreviewRowSerializer(serializers.Serializer):
    session_id = serializers.CharField()
    excerpt = serializers.CharField(allow_blank=True)
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]  # the API field is named label, as Field's own


class TopicLensPreviewSerializer(serializers.Serializer):
    rows = TopicLensPreviewRowSerializer(many=True)


class TopicLensPreviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicLensPreviewSerializer()

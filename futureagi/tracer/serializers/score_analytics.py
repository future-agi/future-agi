from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone
from rest_framework import serializers

from model_hub.models.choices import ScoreSource
from tracer.services.score_analytics import (
    DEFAULT_BINS,
    MAX_BINS,
    OBSERVE_SOURCE_TYPES,
    SCORE_ANALYTICS_MAX_DAYS,
)

DEFAULT_WINDOW_DAYS = 30
# Written answers and comments are paged; far down one searches instead.
MAX_WRITTEN_PAGE = 50
MAX_WRITTEN_OFFSET = 10_000


def validate_score_window(attrs):
    """Fills in the default range and refuses an empty or a too long one."""
    end = attrs.get("end_date") or timezone.now()
    start = attrs.get("start_date") or end - timedelta(days=DEFAULT_WINDOW_DAYS)
    if start >= end:
        raise serializers.ValidationError(
            {"end_date": "The end of the date range must be after its start."}
        )
    if end - start > timedelta(days=SCORE_ANALYTICS_MAX_DAYS):
        raise serializers.ValidationError(
            {
                "start_date": "Annotation scores cover at most "
                f"{SCORE_ANALYTICS_MAX_DAYS} days; narrow the date range."
            }
        )
    attrs["start_date"], attrs["end_date"] = start, end
    return attrs


class _OffsetPreservingDateTimeField(serializers.DateTimeField):
    """Preserve an incoming aware offset instead of normalizing to default TZ."""

    def enforce_timezone(self, value):
        if timezone.is_aware(value):
            return value
        return super().enforce_timezone(value)


class ScoreAnalyticsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    label_id = serializers.UUIDField(required=False)
    compare_label_id = serializers.UUIDField(required=False)
    start_date = _OffsetPreservingDateTimeField(required=False)
    end_date = _OffsetPreservingDateTimeField(required=False)
    score_source = serializers.ChoiceField(
        choices=[source.value for source in ScoreSource], required=False
    )
    source_type = serializers.ChoiceField(
        choices=list(OBSERVE_SOURCE_TYPES), required=False
    )
    annotator_id = serializers.UUIDField(required=False)
    category = serializers.CharField(
        required=False,
        max_length=1000,
        help_text=(
            "Of a categorical score: the category the headline, the change, the "
            "people and the trend are about. Without it, or where the score has "
            "no such category, the one given most often."
        ),
    )
    bins = serializers.IntegerField(
        required=False, min_value=1, max_value=MAX_BINS, default=DEFAULT_BINS
    )
    timezone = serializers.CharField(
        required=False,
        max_length=64,
        help_text=(
            "IANA time zone the days of the trend are in, for example "
            "Asia/Kolkata. When left out, the UTC offset of start_date."
        ),
    )

    def validate_timezone(self, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise serializers.ValidationError("Unknown time zone.") from None
        return value

    def validate(self, attrs):
        attrs = validate_score_window(attrs)
        if attrs.get("compare_label_id") and not attrs.get("label_id"):
            raise serializers.ValidationError(
                {"label_id": "Pick a score before comparing it."}
            )
        if attrs.get("compare_label_id") and attrs.get("compare_label_id") == attrs.get(
            "label_id"
        ):
            raise serializers.ValidationError(
                {"compare_label_id": "Pick two different scores to compare."}
            )
        return attrs


class ScoreOverviewQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    start_date = serializers.DateTimeField(required=False)
    end_date = serializers.DateTimeField(required=False)
    score_source = serializers.ChoiceField(
        choices=[source.value for source in ScoreSource], required=False
    )
    source_type = serializers.ChoiceField(
        choices=list(OBSERVE_SOURCE_TYPES), required=False
    )
    annotator_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        return validate_score_window(attrs)


class ScoreAnalyticsLabelSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()


class ScoreAnalyticsWindowSerializer(serializers.Serializer):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()


class ScoreItemCountsSerializer(serializers.Serializer):
    """How many different traces, spans and sessions some scores are about."""

    traces = serializers.IntegerField()
    spans = serializers.IntegerField()
    sessions = serializers.IntegerField()


class ScoreItemRefSerializer(serializers.Serializer):
    """What was scored. ``title`` is how the trace began, when it is known."""

    source_type = serializers.ChoiceField(choices=list(OBSERVE_SOURCE_TYPES))
    trace_id = serializers.CharField(allow_null=True)
    span_id = serializers.CharField(allow_null=True)
    session_id = serializers.CharField(allow_null=True)
    title = serializers.CharField(allow_null=True)


class ScoreSecondSerializer(serializers.Serializer):
    value = serializers.FloatField()
    category = serializers.CharField()


class ScoreHeadlineSerializer(serializers.Serializer):
    """The number read first: an average, or the share (0 to 1) of ``category``."""

    value = serializers.FloatField(allow_null=True)
    category = serializers.CharField(allow_null=True)
    second = ScoreSecondSerializer(
        allow_null=True,
        help_text="The category given next most often, where chance alone could "
        "have put it first: neither stands out then.",
    )


class ScoreBeforeSerializer(serializers.Serializer):
    n = serializers.IntegerField()
    value = serializers.FloatField(allow_null=True)


class ScoreChangeSerializer(serializers.Serializer):
    delta = serializers.FloatField()
    clear = serializers.BooleanField(
        help_text="Whether the change is larger than chance would explain."
    )
    better = serializers.BooleanField(
        allow_null=True,
        help_text="Null where no direction is known to be good, or none is clear.",
    )


class ScoreMovedAnswerSerializer(serializers.Serializer):
    """One of the stars or categories and its share of the answers, now and in
    the period before."""

    answer = serializers.CharField(
        help_text="The category, or the number of stars: 1, 2 and so on."
    )
    now = serializers.FloatField()
    before = serializers.FloatField()
    better = serializers.BooleanField(
        allow_null=True,
        help_text="Set for the lowest and the highest star alone.",
    )


MOVED_ANSWER_HELP = (
    "The one that was given more or less often than before by more than chance "
    "explains, where ``change`` is not clear."
)


class ScoreSourceCountSerializer(serializers.Serializer):
    score_source = serializers.CharField()
    n = serializers.IntegerField()


class ScoreAnalyticsBucketSerializer(serializers.Serializer):
    lower = serializers.FloatField()
    upper = serializers.FloatField()
    count = serializers.IntegerField()


class ScoreAnalyticsCategorySerializer(serializers.Serializer):
    value = serializers.CharField()
    count = serializers.IntegerField()


class ScoreAnalyticsDistributionSerializer(serializers.Serializer):
    label = ScoreAnalyticsLabelSerializer()  # type: ignore[assignment]  # shadows Field.label
    kind = serializers.ChoiceField(choices=["numeric", "categorical", "text"])
    n = serializers.IntegerField()
    mean = serializers.FloatField(allow_null=True)
    min = serializers.FloatField(allow_null=True)
    max = serializers.FloatField(allow_null=True)
    buckets = ScoreAnalyticsBucketSerializer(many=True)
    categories = ScoreAnalyticsCategorySerializer(many=True)
    categories_truncated = serializers.BooleanField()
    bucket_items = ScoreItemCountsSerializer(
        many=True, help_text="One entry per bucket, in the same order."
    )
    category_items = ScoreItemCountsSerializer(
        many=True, help_text="One entry per category, in the same order."
    )


class ScoreAnalyticsRatioSerializer(serializers.Serializer):
    value = serializers.CharField()
    ratio = serializers.FloatField()


class ScoreAnalyticsTrendPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    n = serializers.IntegerField()
    mean = serializers.FloatField(allow_null=True)
    ratios = ScoreAnalyticsRatioSerializer(many=True)
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    items = ScoreItemCountsSerializer()
    unusual = serializers.BooleanField(
        help_text="Whether the average, or the share of the headline's category, "
        "is further from the other points than chance would explain."
    )


class ScoreAnalyticsPointSerializer(serializers.Serializer):
    x = serializers.FloatField()
    y = serializers.FloatField()
    # Trace scores pair by trace, span scores by span; a span names its trace.
    trace_id = serializers.CharField(allow_null=True)
    span_id = serializers.CharField(allow_null=True)


class ScoreAnalyticsPairSerializer(serializers.Serializer):
    a = serializers.CharField()
    b = serializers.CharField()
    # As in a point.
    trace_id = serializers.CharField(allow_null=True)
    span_id = serializers.CharField(allow_null=True)


class ScoreScaleSerializer(serializers.Serializer):
    """The lowest and highest answer the score allows, where it says so."""

    min = serializers.FloatField(allow_null=True)
    max = serializers.FloatField(allow_null=True)


class ScoreAnalyticsAgreementSerializer(serializers.Serializer):
    label = ScoreAnalyticsLabelSerializer()  # type: ignore[assignment]  # shadows Field.label
    scale = ScoreScaleSerializer()
    kind = serializers.ChoiceField(choices=["numeric", "categorical", "incompatible"])
    status = serializers.ChoiceField(
        choices=["ok", "insufficient_overlap", "incompatible"]
    )
    n = serializers.IntegerField()
    min_overlap = serializers.IntegerField()
    pearson = serializers.FloatField(allow_null=True)
    spearman = serializers.FloatField(allow_null=True)
    kappa = serializers.FloatField(allow_null=True)
    accuracy = serializers.FloatField(allow_null=True)
    labels = serializers.ListField(child=serializers.CharField())
    matrix = serializers.ListField(
        child=serializers.ListField(child=serializers.IntegerField())
    )
    points = ScoreAnalyticsPointSerializer(many=True)
    points_truncated = serializers.BooleanField()
    pairs = ScoreAnalyticsPairSerializer(
        many=True,
        help_text=(
            "Of two categorical scores: the items that have both, those on "
            "which they differ first."
        ),
    )


class ScoreApartSerializer(serializers.Serializer):
    n = serializers.IntegerField(
        help_text="How many items this person and others have scored."
    )
    delta = serializers.FloatField(
        help_text="How far this person's answers are from the others' on these."
    )


class ScoreGiverSerializer(serializers.Serializer):
    """One person, or all end users, API calls or imports together."""

    score_source = serializers.CharField()
    annotator_id = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_null=True)
    n = serializers.IntegerField()
    value = serializers.FloatField(allow_null=True)
    apart = ScoreApartSerializer(
        allow_null=True,
        help_text="Set for a person whose answers are further from the others' "
        "on the same items than chance would explain.",
    )
    items = ScoreItemCountsSerializer()
    last_at = serializers.DateTimeField()


class ScoreGivenBySerializer(serializers.Serializer):
    """One person, or all end users, API calls or imports together: a choice
    of whose scores to look at (``score_source`` and ``annotator_id``)."""

    score_source = serializers.CharField()
    annotator_id = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_null=True)
    n = serializers.IntegerField()


class ScoreReviewerAnswerSerializer(serializers.Serializer):
    """What one person, or the end user, said of a listed item, and why where
    they wrote it."""

    id = serializers.UUIDField()
    score_source = serializers.CharField()
    annotator_id = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_null=True)
    value = serializers.FloatField(allow_null=True)
    values = serializers.ListField(child=serializers.CharField())
    comment = serializers.CharField(allow_null=True)


class ScoreMajoritySerializer(serializers.Serializer):
    """The answer more than half of them gave, and how many did."""

    value = serializers.FloatField(allow_null=True)
    values = serializers.ListField(child=serializers.CharField())
    n = serializers.IntegerField()


class ScoreDifferenceSerializer(serializers.Serializer):
    item = ScoreItemRefSerializer()
    at = serializers.DateTimeField()
    gap = serializers.FloatField(allow_null=True)
    majority = ScoreMajoritySerializer(allow_null=True)
    answers = ScoreReviewerAnswerSerializer(many=True)


TIED_HELP = (
    "On how many of the items they differ on no answer was given by more than "
    "half of them: another answer settles those."
)
DIFFERENCES_HELP = "Those without a majority first, then the furthest apart."


class ScoreReviewersSerializer(serializers.Serializer):
    """How the people who scored the same things agree."""

    n = serializers.IntegerField()
    items = ScoreItemCountsSerializer()
    min_overlap = serializers.IntegerField()
    agreed = serializers.IntegerField()
    expected = serializers.FloatField(
        allow_null=True,
        help_text="How many would be the same if the answers were dealt at random.",
    )
    alpha = serializers.FloatField(allow_null=True, help_text="Krippendorff's alpha.")
    beyond_chance = serializers.BooleanField(
        help_text="Whether they agree more than chance would explain."
    )
    typical_gap = serializers.FloatField(allow_null=True)
    random_gap = serializers.FloatField(allow_null=True)
    differ = serializers.IntegerField()
    tied = serializers.IntegerField(help_text=TIED_HELP)
    differences = ScoreDifferenceSerializer(many=True, help_text=DIFFERENCES_HELP)


class ScoreOpposedSerializer(serializers.Serializer):
    reviewers = serializers.ListField(child=serializers.CharField())
    end_user = serializers.ListField(child=serializers.CharField())
    n = serializers.IntegerField()


class ScoreEndUsersSerializer(serializers.Serializer):
    """What reviewers said of the things an end user scored too, against what
    the end user said."""

    n = serializers.IntegerField()
    items = ScoreItemCountsSerializer()
    same = serializers.IntegerField(
        help_text="On how many the reviewers and the end user all said the same."
    )
    differ = serializers.IntegerField()
    tied = serializers.IntegerField(help_text=TIED_HELP)
    reviewers_mean = serializers.FloatField(allow_null=True)
    end_users_mean = serializers.FloatField(allow_null=True)
    opposed = ScoreOpposedSerializer(
        many=True,
        help_text="Where every reviewer gave one answer and the end user another.",
    )
    differences = ScoreDifferenceSerializer(many=True, help_text=DIFFERENCES_HELP)


class ScoreSaidMostSerializer(serializers.Serializer):
    """A written answer given more than once."""

    text = serializers.CharField()
    n = serializers.IntegerField()
    items = ScoreItemCountsSerializer()


class ScoreCompareWithSerializer(serializers.Serializer):
    """A score that can be set against this one."""

    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()
    n = serializers.IntegerField(
        allow_null=True,
        help_text="How many traces and spans have both; null where the range "
        "holds too many scores to count them.",
    )


class ScoreWrittenSerializer(serializers.Serializer):
    """A written answer, or the comment left beside another answer."""

    text = serializers.CharField()
    value = serializers.FloatField(allow_null=True)
    values = serializers.ListField(child=serializers.CharField())
    score_source = serializers.CharField()
    name = serializers.CharField(allow_null=True)
    at = serializers.DateTimeField()
    item = ScoreItemRefSerializer()


class ScoreFormSerializer(serializers.Serializer):
    """What an answer to the score can be, to ask for one beside a trace."""

    choices = serializers.ListField(
        child=serializers.CharField(), help_text="The options of a categorical score."
    )
    multi_choice = serializers.BooleanField()
    step = serializers.FloatField(allow_null=True)
    allow_notes = serializers.BooleanField()


class ScoreDetailsSerializer(serializers.Serializer):
    headline = ScoreHeadlineSerializer()
    scale = ScoreScaleSerializer()
    form = ScoreFormSerializer()
    items = ScoreItemCountsSerializer()
    before = ScoreBeforeSerializer(allow_null=True)
    before_window = ScoreAnalyticsWindowSerializer()
    before_too_many = serializers.BooleanField()
    before_shares = serializers.ListField(
        child=serializers.FloatField(),
        help_text="The share of the answers of the period before for each star "
        "or category of the distribution, in the same order. Empty where there "
        "is no such answer, and for other kinds of score.",
    )
    change = ScoreChangeSerializer(allow_null=True)
    moved_answer = ScoreMovedAnswerSerializer(
        allow_null=True, help_text=MOVED_ANSWER_HELP
    )
    people = ScoreGiverSerializer(many=True)
    people_total = serializers.IntegerField()
    given_by = ScoreGivenBySerializer(
        many=True, help_text="Everyone who gave this score in the range, unfiltered."
    )
    reviewers = ScoreReviewersSerializer(allow_null=True)
    end_users = ScoreEndUsersSerializer(allow_null=True)
    said_most = ScoreSaidMostSerializer(many=True)
    written = ScoreWrittenSerializer(many=True)
    written_total = serializers.IntegerField()
    compare_with = ScoreCompareWithSerializer(many=True)
    items_from = serializers.DateTimeField(
        allow_null=True,
        help_text="When the first of the scored traces, spans and sessions began: "
        "from when on a list has to look to hold them. Null when it is unknown.",
    )
    last_at = serializers.DateTimeField(allow_null=True)


class ScoreWrittenQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    label_id = serializers.UUIDField()
    start_date = serializers.DateTimeField(required=False)
    end_date = serializers.DateTimeField(required=False)
    score_source = serializers.ChoiceField(
        choices=[source.value for source in ScoreSource], required=False
    )
    source_type = serializers.ChoiceField(
        choices=list(OBSERVE_SOURCE_TYPES), required=False
    )
    annotator_id = serializers.UUIDField(required=False)
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=200,
        default="",
        help_text="Only answers or comments that contain this text.",
    )
    offset = serializers.IntegerField(
        required=False, min_value=0, max_value=MAX_WRITTEN_OFFSET, default=0
    )
    limit = serializers.IntegerField(
        required=False, min_value=1, max_value=MAX_WRITTEN_PAGE, default=20
    )

    def validate(self, attrs):
        return validate_score_window(attrs)


class ScoreWhereQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    label_id = serializers.UUIDField()
    start_date = serializers.DateTimeField(required=False)
    end_date = serializers.DateTimeField(required=False)
    score_source = serializers.ChoiceField(
        choices=[source.value for source in ScoreSource], required=False
    )
    source_type = serializers.ChoiceField(
        choices=list(OBSERVE_SOURCE_TYPES), required=False
    )
    annotator_id = serializers.UUIDField(required=False)
    category = serializers.CharField(
        required=False,
        max_length=1000,
        help_text="Of a categorical score: the category the results are about.",
    )

    def validate(self, attrs):
        return validate_score_window(attrs)


class ScoreWhereItemsSerializer(serializers.Serializer):
    traces = serializers.IntegerField(help_text="Traces that were scored themselves.")
    of_spans = serializers.IntegerField(help_text="Traces of which a span was scored.")


class ScoreWhereValueSerializer(serializers.Serializer):
    """The answers about the traces that have one value of an attribute, set
    against all other answers."""

    value = serializers.CharField()
    now = ScoreBeforeSerializer()
    before = ScoreBeforeSerializer(allow_null=True)
    rest = ScoreBeforeSerializer()
    rest_before = ScoreBeforeSerializer(allow_null=True)
    differs = serializers.BooleanField(
        help_text="Whether the result differs from that of the rest by more "
        "than chance explains, with all that were tried counted in."
    )
    moved = serializers.BooleanField(
        help_text="Whether it moved otherwise than the rest since the period "
        "before, in the same sense."
    )
    items = ScoreWhereItemsSerializer()


class ScoreWhereKeySerializer(serializers.Serializer):
    key = serializers.CharField()
    values = ScoreWhereValueSerializer(many=True)


class ScoreWhereTopSerializer(serializers.Serializer):
    key = serializers.CharField()
    value = serializers.CharField()


class ScoreWhereSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=["ok", "no_result", "too_few", "too_many", "unavailable"],
        help_text="Why nothing is sorted: the score is text, has too few "
        "answers about traces, or too many traces to read, or the read failed.",
    )
    tried = serializers.IntegerField(
        help_text="How many comparisons were made: a finding has to be unlikely "
        "among all of them."
    )
    keys = ScoreWhereKeySerializer(
        many=True, help_text="The attribute with what stands out most first."
    )
    top = ScoreWhereTopSerializer(
        allow_null=True,
        help_text="What stands out most, where anything does.",
    )
    traces = serializers.IntegerField(
        required=False, help_text="How many scored traces were sorted."
    )
    scored_traces = serializers.IntegerField(
        required=False,
        help_text="How many the range holds. More than ``traces`` where there "
        "are too many to read: the newest are sorted then.",
    )
    counted_from = serializers.DateTimeField(
        required=False,
        help_text="Since when the sorted ones were scored, where those are not all.",
    )
    before_left_out = serializers.BooleanField(
        required=False,
        help_text="Whether the period before is not compared because both "
        "together are too many to read.",
    )


class ScoreWrittenPageSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    written = ScoreWrittenSerializer(many=True)


class ScoreAnalyticsResponseSerializer(serializers.Serializer):
    labels = ScoreAnalyticsLabelSerializer(many=True)
    labels_truncated = serializers.BooleanField()
    window = ScoreAnalyticsWindowSerializer()
    distribution = ScoreAnalyticsDistributionSerializer(allow_null=True)
    trend = ScoreAnalyticsTrendPointSerializer(many=True)
    trend_step = serializers.ChoiceField(choices=["day", "week"])
    counted_from = serializers.DateTimeField(
        allow_null=True,
        help_text="Set when the range holds more answers than are read: the "
        "report covers those given from then on, and ``window`` starts there.",
    )
    agreement = ScoreAnalyticsAgreementSerializer(allow_null=True)
    details = ScoreDetailsSerializer(allow_null=True)


class ScoreSpreadBarSerializer(serializers.Serializer):
    """A bar of the small drawing: a category, or a range of numbers. Neither
    is set on the bar that holds the remaining categories."""

    value = serializers.CharField(allow_null=True)
    lower = serializers.FloatField(allow_null=True)
    upper = serializers.FloatField(allow_null=True)
    count = serializers.IntegerField()


class ScoreSaidSerializer(serializers.Serializer):
    text = serializers.CharField()
    n = serializers.IntegerField()


class ScoreOverviewRowSerializer(serializers.Serializer):
    label = ScoreAnalyticsLabelSerializer()  # type: ignore[assignment]  # shadows Field.label
    kind = serializers.ChoiceField(choices=["numeric", "categorical", "text"])
    n = serializers.IntegerField()
    headline = ScoreHeadlineSerializer()
    said_most = ScoreSaidSerializer(
        allow_null=True,
        help_text="Of a text score: what was written most often, or the latest "
        "where nothing was written twice (``n`` is 1).",
    )
    scale = ScoreScaleSerializer()
    spread = ScoreSpreadBarSerializer(many=True)
    before = ScoreBeforeSerializer(allow_null=True)
    change = ScoreChangeSerializer(allow_null=True)
    moved_answer = ScoreMovedAnswerSerializer(
        allow_null=True, help_text=MOVED_ANSWER_HELP
    )
    people = serializers.IntegerField()
    differ = serializers.IntegerField(
        help_text="On how many traces, spans and sessions the people who "
        "scored them gave different answers."
    )
    tied = serializers.IntegerField(help_text=TIED_HELP)
    sources = ScoreSourceCountSerializer(many=True)
    last_at = serializers.DateTimeField()


class ScoreOverviewResponseSerializer(serializers.Serializer):
    window = ScoreAnalyticsWindowSerializer()
    before_window = ScoreAnalyticsWindowSerializer()
    labels_truncated = serializers.BooleanField()
    n = serializers.IntegerField()
    items = ScoreItemCountsSerializer()
    people = serializers.IntegerField()
    sources = ScoreSourceCountSerializer(many=True)
    given_by = ScoreGivenBySerializer(
        many=True, help_text="Everyone who gave a score in the range, unfiltered."
    )
    counted_from = serializers.DateTimeField(
        allow_null=True,
        help_text="Set when the range holds more scores than are read: the "
        "numbers cover those given from then on.",
    )
    before_counted = serializers.BooleanField()
    scores = ScoreOverviewRowSerializer(many=True)
    unscored = ScoreAnalyticsLabelSerializer(many=True)
    last_at = serializers.DateTimeField(allow_null=True)


class ScoreAnalyticsEnvelopeSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ScoreAnalyticsResponseSerializer()


class ScoreWrittenEnvelopeSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ScoreWrittenPageSerializer()


class ScoreWhereEnvelopeSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ScoreWhereSerializer()


class ScoreOverviewEnvelopeSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ScoreOverviewResponseSerializer()

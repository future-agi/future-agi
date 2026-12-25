"""Requests and responses of the organization-wide Topics reads:
GET /tracer/topics/org-overview/ (E21, the All projects page),
GET /tracer/topics/pricing/ (E38) and POST /tracer/topics/dashboard-widget/
(E43)."""

from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from tracer.serializers.filters import SessionFilterListQueryParamField

DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=92)
ENDS_BEFORE_START = "The date range ends before it starts."
COMPARE_PATTERN = r"^(none|prev7|prev30|release:[0-9a-fA-F-]{36})$"
WIDGET_VIEW_PATTERN = (
    r"^(org_overview|map|explore:(moved|fixfirst|hurt|trends|silent|evals|spend))$"
)
STATUSES = ("off", "previewing", "backfilling", "live", "paused_credits")


# ─── E21 ─────────────────────────────────────────────────────────────────────
class TopicsOrgOverviewQuerySerializer(serializers.Serializer):
    # The past week by default; at most 92 days.
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    compare = serializers.RegexField(COMPARE_PATTERN, required=False, default="prev7")
    # The All projects filters, in the Observe wire format (URL-encoded JSON).
    filters = SessionFilterListQueryParamField(required=False)
    # "counts": the page's first answer under a new filter, each project's
    # numbers without its topics, the shared topics or the movers; "all"
    # (the default): the whole page.
    part = serializers.ChoiceField(
        choices=("all", "counts"), required=False, default="all"
    )

    def validate(self, attrs):
        end = attrs.get("end") or timezone.now()
        start = attrs.get("start") or end - DEFAULT_WINDOW
        if start >= end:
            raise serializers.ValidationError(ENDS_BEFORE_START)
        attrs["start"] = max(start, end - MAX_WINDOW)
        attrs["end"] = end
        attrs["compare"] = (attrs.get("compare") or "prev7").lower()
        attrs["filters"] = list(attrs.get("filters") or [])
        return attrs


class OrgUnitLabelSerializer(serializers.Serializer):
    one = serializers.CharField()
    many = serializers.CharField()  # type: ignore[assignment]  # the API field is named many, as BaseSerializer's own


class OrgOutcomesSerializer(serializers.Serializer):
    resolved = serializers.IntegerField()
    partial = serializers.IntegerField()  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    escalated = serializers.IntegerField()
    unresolved = serializers.IntegerField()
    unclear = serializers.IntegerField()


class OrgMeasureSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    value = serializers.FloatField(allow_null=True)
    previous = serializers.FloatField(allow_null=True)
    delta = serializers.FloatField(allow_null=True)
    significant = serializers.BooleanField()


class OrgWorthSerializer(serializers.Serializer):
    text = serializers.CharField()
    topic_id = serializers.UUIDField(allow_null=True)
    lens = serializers.CharField()
    # The change card's kind: regression, new, unmet, cost …
    kind = serializers.CharField(allow_blank=True)
    tooltip = serializers.CharField(allow_blank=True)
    # Set for a regression on an unfiltered page.
    delta = serializers.FloatField(allow_null=True)


class OrgProjectRowSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    name = serializers.CharField()
    source = serializers.CharField(allow_blank=True)  # type: ignore[assignment]  # the API field is named source, as Field's own
    unit_label = OrgUnitLabelSerializer()
    status = serializers.ChoiceField(choices=STATUSES)
    # Live or paused for credits.
    topics_live = serializers.BooleanField()
    paused = serializers.BooleanField()
    # False when filters are set and nothing in the project matches them.
    matched = serializers.BooleanField()
    sessions = serializers.IntegerField(allow_null=True)
    sessions_all = serializers.IntegerField(allow_null=True)
    previous_sessions = serializers.IntegerField(allow_null=True)
    # The share of the project's units Topics reads, by its setting: the counts
    # are of those.
    coverage_rate = serializers.FloatField(allow_null=True)
    # Units per UTC day, the last 7 days of the window.
    daily = serializers.ListField(child=serializers.IntegerField(), allow_null=True)
    outcomes = OrgOutcomesSerializer(allow_null=True)
    measure = OrgMeasureSerializer(allow_null=True)
    worth_a_look = OrgWorthSerializer(allow_null=True)
    new_topics = serializers.IntegerField(allow_null=True)
    suggested = serializers.IntegerField(allow_null=True)
    # How far the first sort got, while it runs.
    sorting_pct = serializers.FloatField(allow_null=True)


class OrgTotalSerializer(serializers.Serializer):
    sessions = serializers.IntegerField()
    matched_sessions = serializers.IntegerField()


class OrgSharedPartSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    project_name = serializers.CharField()
    topic_id = serializers.UUIDField()
    lens = serializers.CharField()
    name = serializers.CharField()
    sessions = serializers.IntegerField()
    outcomes = OrgOutcomesSerializer()
    resolved_rate = serializers.FloatField(allow_null=True)
    unit_label = OrgUnitLabelSerializer()


class OrgSharedTopicSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    per_project = OrgSharedPartSerializer(many=True)


class OrgMoverSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    project_name = serializers.CharField()
    topic_id = serializers.UUIDField()
    lens = serializers.CharField()
    lens_name = serializers.CharField()
    name = serializers.CharField()
    sessions = serializers.IntegerField()
    unit_label = OrgUnitLabelSerializer()
    measure_label = serializers.CharField()
    to = serializers.FloatField()
    delta = serializers.FloatField()
    improved = serializers.BooleanField()
    # Whether the change can be told from the usual ups and downs. Additive.
    significant = serializers.BooleanField(required=False)
    # The measure per day over the 14 days ending at the window's end.
    sparkline = serializers.ListField(
        child=serializers.FloatField(allow_null=True), allow_empty=True
    )

    def get_fields(self):
        fields = super().get_fields()
        # "from" is a Python keyword, so it is declared here.
        fields["from"] = serializers.FloatField()
        return fields


class TopicsOrgOverviewResultSerializer(serializers.Serializer):
    projects = OrgProjectRowSerializer(many=True)
    total = OrgTotalSerializer()
    shared_topics = OrgSharedTopicSerializer(many=True)
    movers = OrgMoverSerializer(many=True)
    # Additive: the last build, answered while a newer one is being built:
    # read again in a few seconds, the newer one answers.
    refreshing = serializers.BooleanField(required=False)


class TopicsOrgOverviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicsOrgOverviewResultSerializer()


# ─── E38 ─────────────────────────────────────────────────────────────────────
class TopicsPricingQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()


class TopicsReadingPricesSerializer(serializers.Serializer):
    fast = serializers.FloatField(allow_null=True)
    balanced = serializers.FloatField(allow_null=True)
    thorough = serializers.FloatField(allow_null=True)


class TopicsPerThousandSerializer(serializers.Serializer):
    # Credits per 1,000 sessions read, by reading model.
    topics = TopicsReadingPricesSerializer()
    # Credits per 1,000 answers in Ask.
    ask = serializers.FloatField(allow_null=True)
    # Credits per 1,000 sessions in a report.
    reports = serializers.FloatField(allow_null=True)


class TopicsWeekEstimateSerializer(serializers.Serializer):
    sessions = serializers.IntegerField(allow_null=True)
    credits = serializers.FloatField(allow_null=True)


class TopicsCapSerializer(serializers.Serializer):
    credits = serializers.FloatField(allow_null=True)
    used = serializers.FloatField(allow_null=True)
    paused = serializers.BooleanField()


class TopicsPricingResultSerializer(serializers.Serializer):
    # False on self-hosted and OSS: every credit number is null.
    billed = serializers.BooleanField()
    per_1k = TopicsPerThousandSerializer()
    week_estimate = TopicsWeekEstimateSerializer()
    cap = TopicsCapSerializer()


class TopicsPricingResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicsPricingResultSerializer()


# ─── E43 ─────────────────────────────────────────────────────────────────────
class TopicsDashboardWidgetRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    view = serializers.RegexField(WIDGET_VIEW_PATTERN)
    params = serializers.DictField(required=False, default=dict)


class TopicsDashboardWidgetResultSerializer(serializers.Serializer):
    dashboard_id = serializers.UUIDField()
    widget_id = serializers.UUIDField()
    dashboard_name = serializers.CharField()
    url = serializers.CharField()


class TopicsDashboardWidgetResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicsDashboardWidgetResultSerializer()

import json
import math
from collections.abc import Mapping

from django.db.models import Model
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers
from rest_framework.settings import api_settings

from accounts.serializers.user import UserSerializer
from model_hub.models.choices import ScoreSource
from tfc.utils.api_serializers import (
    ApiErrorObjectSerializer,
    ApiErrorResponseSerializer,
    StrictInputMixin,
)
from tfc.utils.serializer_fields import JsonValueField
from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.tenant_scope import caller_organization
from tfc.utils.webhook_delivery import validate_webhook_url
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.monitor import (
    SCORE_SOURCE_FILTER_KEY,
    AlertTypeChoices,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
    ThresholdRuleChoices,
    UserAlertMonitor,
    UserAlertMonitorLog,
)
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.serializers.filters import (
    OBSERVE_GRAPH_METRIC_STATISTIC_CHOICES,
    StrictInputSerializer,
    filter_list_field,
    filter_list_query_param_field,
)
from tracer.utils import monitor_anomaly
from tracer.utils.monitor import (
    ANNOTATION_SCORE_OUTPUT_TYPES,
    annotation_score_label,
    categorical_label_options,
    period_seconds_for,
    uses_choice_threshold,
)

OBSERVATION_SPAN_TYPES = [t[0] for t in ObservationSpan.OBSERVATION_SPAN_TYPES]
SCORE_SOURCES = [source.value for source in ScoreSource]
# Filter keys that narrow the spans a metric reads. A feedback-score monitor
# reads scores, not spans, so it takes none of them.
SPAN_FILTER_KEYS = ("observation_type", "span_attributes_filters")


def annotation_score_metric_name(monitor) -> str:
    """A feedback-score monitor's metric as its label reads: "helpfulness",
    "quality (Good)" for a categorical option, "Invalid label" when the label
    is gone."""
    label = annotation_score_label(monitor.project, monitor.metric)
    if label is None:
        return "Invalid label"
    if monitor.threshold_metric_value and label.type == "categorical":
        return f"{label.name} ({monitor.threshold_metric_value})"
    return label.name

# A new value in any of these changes how the monitor's thresholds are judged,
# so a monitor saved before the threshold update moves to the current rule. A
# name, filter, notification or mute change keeps the rule it was saved with.
THRESHOLD_RULE_FIELDS = (
    "threshold_type",
    "threshold_operator",
    "critical_threshold_value",
    "warning_threshold_value",
    "auto_threshold_time_window",
    "alert_frequency",
    "metric_type",
    "metric",
    "threshold_metric_value",
)


def _stored_value(value):
    """A blank text value is stored as no value."""
    return None if value == "" else value


# A static alert on these metrics compares a share, from 0 to 1, with its
# thresholds, so a level outside that range is one the share never crosses: the
# alert never fires, or fires on every check. The alert form refuses such a
# level with these sentences, and so does the server.
SHARE_RANGE_MESSAGES = {
    MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES.value: (
        "Enter a share from 0 to 1, for example 0.2 for 20% of providers."
    ),
    MonitorMetricTypeChoices.LLM_API_FAILURE_RATES.value: (
        "Enter a share from 0 to 1, for example 0.2 for 20% of LLM calls."
    ),
    MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING.value: (
        "Enter a share from 0 to 1, for example 0.2 for 20% of function calls."
    ),
    MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES.value: (
        "Enter a share from 0 to 1, for example 0.9 for 90% of sessions."
    ),
}
SHARE_THRESHOLD_FIELDS = ("critical_threshold_value", "warning_threshold_value")


def _number_or_none(value):
    """A threshold as a number, or None when it is empty or not a number (the
    field's own check answers those)."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _switches_off(data):
    """True when the request mutes the alert, read as the mute field reads it.
    A value the field cannot read is no switch; the field refuses it."""
    try:
        return data.get("is_mute") in serializers.BooleanField.TRUE_VALUES
    except TypeError:
        return False


def _same_value(value, saved):
    """True when a value read from the request is the one the alert holds: a
    related row by its key, a level as a number, a blank text as no value."""
    if isinstance(value, Model):
        value = value.pk
    return _stored_value(value) == _stored_value(saved)


def threshold_words(value) -> str | None:
    """Words for a saved threshold that is not a finite number; None otherwise.

    The words say the value itself: "Infinity", "-Infinity", or "Not a
    number" for NaN.
    """
    if value is None or math.isfinite(value):
        return None
    if math.isnan(value):
        return "Not a number"
    return "Infinity" if value > 0 else "-Infinity"


class ThresholdWordsMixin:
    """Sends an infinite or not-a-number threshold as null, with its words.

    PostgreSQL float columns hold Infinity and NaN, and an alert body such as
    1e309, "Infinity" or "NaN" saves them. Strict JSON has no token for either,
    so the answer says the level in ``<level>_threshold_label`` instead. A
    finite threshold answers as before, with no label.
    """

    def to_representation(self, instance):
        data = super().to_representation(instance)
        for level in ("critical", "warning"):
            field = f"{level}_threshold_value"
            words = threshold_words(data.get(field))
            if words is not None:
                data[field] = None
                data[f"{level}_threshold_label"] = words
        return data


THRESHOLD_LEVEL_FIELDS = ("critical_threshold_value", "warning_threshold_value")
THRESHOLD_NOT_A_NUMBER = "Enter a number for the threshold."


class FiniteThresholdField(serializers.FloatField):
    """A threshold level, which must be a finite number.

    Python's JSON parser reads 1e309 as infinity, and a float field reads the
    text "1e309", "Infinity", "-Infinity" or "NaN" as infinity or not-a-number.
    No alert can be judged by such a level, so it is refused before any other
    rule, the minimum included. A level saved that way before stays as saved
    while an update leaves it out.
    """

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if not math.isfinite(value):
            raise serializers.ValidationError(THRESHOLD_NOT_A_NUMBER, code="invalid")
        return value


class UserAlertMonitorCreateResponseSerializer(serializers.Serializer):
    """The existing HTTP 200 GeneralMethods string-result envelope, not a model."""

    status = serializers.ChoiceField(choices=[True])
    result = serializers.CharField()


class UserAlertMonitorEntitlementResponseSerializer(ApiErrorResponseSerializer):
    """FeatureUnavailable as emitted by custom_exception_handler before creation."""

    error = ApiErrorObjectSerializer()  # type: ignore[assignment]  # nested object replaces the base string field
    upgrade_required = serializers.BooleanField()
    upgrade_cta = JsonValueField(required=False)


class UserAlertMonitorListQuerySerializer(serializers.Serializer):
    page_number = serializers.IntegerField(
        min_value=0, default=0, help_text="Zero-based page number."
    )
    page_size = serializers.IntegerField(min_value=1, max_value=100, default=30)
    search_text = serializers.CharField(required=False, allow_blank=True)
    project_id = serializers.ListField(child=serializers.UUIDField(), required=False)
    status = serializers.ListField(
        child=serializers.ChoiceField(choices=["triggered", "healthy"]), required=False
    )
    metric_type = serializers.ListField(child=serializers.CharField(), required=False)
    sort_by = serializers.CharField(required=False)
    sort_direction = serializers.ChoiceField(choices=["asc", "desc"], required=False)


class UserAlertMonitorListColumnSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    is_visible = serializers.BooleanField()


class UserAlertMonitorTrendSerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField()
    count = serializers.IntegerField(min_value=0)


class UserAlertMonitorListItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()
    metric_type = serializers.CharField()
    filters = serializers.JSONField(allow_null=True)
    status = serializers.ChoiceField(choices=["triggered", "healthy", "needs_project"])
    no_of_alerts = serializers.IntegerField(min_value=0)
    last_triggered = serializers.DateTimeField(allow_null=True)
    is_mute = serializers.BooleanField()
    pagerduty_configured = serializers.BooleanField()
    slack_configured = serializers.BooleanField()
    webhook_configured = serializers.BooleanField()
    threshold_type = serializers.ChoiceField(
        choices=ThresholdCalculationMethodChoices.choices,
    )
    threshold_rule = serializers.ChoiceField(
        choices=ThresholdRuleChoices.choices,
        help_text="How the saved thresholds are judged: earlier for monitors saved before the threshold update and not edited since, current otherwise.",
    )
    trends = UserAlertMonitorTrendSerializer(many=True)


class UserAlertMonitorListMetadataSerializer(serializers.Serializer):
    total_rows = serializers.IntegerField(min_value=0)
    total_pages = serializers.IntegerField(min_value=0)


class UserAlertMonitorListResultSerializer(serializers.Serializer):
    column_config = UserAlertMonitorListColumnSerializer(many=True)
    table = UserAlertMonitorListItemSerializer(many=True)
    metadata = UserAlertMonitorListMetadataSerializer()


class UserAlertMonitorListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = UserAlertMonitorListResultSerializer()


class MonitorDeliveryCredentialsSerializer(serializers.ModelSerializer):
    """Expose presence, never delivery credentials, on every monitor read."""

    pagerduty_configured = serializers.SerializerMethodField()
    slack_configured = serializers.SerializerMethodField()
    webhook_configured = serializers.SerializerMethodField()

    class Meta:
        extra_kwargs = {
            field: {"write_only": True}
            for field in (
                "pagerduty_routing_key",
                "slack_webhook_url",
                "webhook_url",
            )
        }

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_pagerduty_configured(self, obj):
        return bool(obj.pagerduty_routing_key)

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_slack_configured(self, obj):
        return bool(obj.slack_webhook_url)

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_webhook_configured(self, obj):
        return bool(obj.webhook_url)


MONITOR_CREDENTIAL_FIELDS = (
    "pagerduty_routing_key", "slack_webhook_url", "webhook_url", "dynatrace_api_token",
)


class UserAlertMonitorSerializer(ThresholdWordsMixin, MonitorDeliveryCredentialsSerializer):
    dynatrace_api_token = serializers.CharField(
        write_only=True, required=False, allow_blank=True, allow_null=True, max_length=255
    )

    def validate_dynatrace_environment_url(self, value):
        if value:
            if "?" in value or "#" in value:
                raise serializers.ValidationError("Environment URL must not contain a query or fragment.")
            try:
                validate_webhook_url(value, https_only=True)
            except SsrfBlocked as error:
                raise serializers.ValidationError(str(error)) from None
        return value

    project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.filter(trace_type="observe"), required=True
    )
    name = serializers.CharField(required=True)
    metric_name = serializers.SerializerMethodField()
    # Switching from email to webhook explicitly clears the email channel.
    notification_emails = serializers.ListField(
        child=serializers.EmailField(), required=False, allow_empty=True
    )

    class Meta:
        model = UserAlertMonitor
        fields = "__all__"
        read_only_fields = (
            "last_checked_at",
            "logs",
            "deleted",
            "deleted_at",
            "threshold_rule",
            "last_evaluation_state",
            "last_evaluation_at",
        )
        # Switching from email to webhook explicitly clears the email channel.
        extra_kwargs = {
            **MonitorDeliveryCredentialsSerializer.Meta.extra_kwargs,
            "notification_emails": {"allow_empty": True},
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from tracer.serializers.relation_scope import scope_relations

        scope_relations(self, {"project": ("organization", "workspace")})
        self.fields["project"].queryset = self.fields["project"].queryset.filter(
            trace_type="observe"
        )
        # Set when the request only switches a saved alert off.
        self._switching_off_only = False

    def build_standard_field(self, field_name, model_field):
        field_class, field_kwargs = super().build_standard_field(
            field_name, model_field
        )
        if field_name in THRESHOLD_LEVEL_FIELDS:
            # The model's own arguments (null allowed, minimum 0) are kept, so
            # the API schema stays the same.
            field_class = FiniteThresholdField
        return field_class, field_kwargs

    def get_metric_name(self, obj):
        if obj.metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS.value:
            if obj.metric:
                eval_config = (
                    CustomEvalConfig.objects.filter(
                        id=obj.metric,
                        project=obj.project,
                        deleted=False,
                    )
                    .select_related("eval_template")
                    .first()
                )
                if eval_config:
                    metric_name = eval_config.name or eval_config.eval_template.name
                    if obj.threshold_metric_value and uses_choice_threshold(
                        eval_config.eval_template
                    ):
                        metric_name += f" ({obj.threshold_metric_value})"
                    return metric_name
                return "Invalid Eval"
        if obj.metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE.value:
            return annotation_score_metric_name(obj)
        return obj.get_metric_type_display()

    def validate_webhook_url(self, value):
        if value:
            try:
                validate_webhook_url(value)
            except SsrfBlocked as error:
                raise serializers.ValidationError(str(error)) from None
        return value

    def validate_notification_emails(self, value):
        if value and len(value) > 5:
            raise serializers.ValidationError(
                "You can specify at most 5 notification emails."
            )
        return value

    def _validate_project_organization(self, project, organization):
        if project and organization and project.organization != organization:
            raise serializers.ValidationError(
                "This project does not belong to the provided organization."
            )

    def _validate_unique_name(self, project, name):
        if project and name:
            queryset = UserAlertMonitor.objects.filter(project=project, name=name)
            if self.instance:
                queryset = queryset.exclude(pk=self.instance.pk)
            if queryset.exists():
                raise serializers.ValidationError(
                    f"An alert with the name '{name}' already exists in this project."
                )

    def _validate_metric_type(self, data, choice_from_row=False):
        """Returns True when a stored choice on a scoring eval should be
        dropped rather than rejected (see `validate`)."""
        metric_type = data.get("metric_type")
        metric = data.get("metric")
        project = data.get("project")
        threshold_metric_value = data.get("threshold_metric_value")
        if data.get("alert_when", "point") == "confident" and (
            metric_type != MonitorMetricTypeChoices.DERIVED_METRIC.value
            or data.get("threshold_type") != "static"
            or data.get("threshold_operator") not in ("greater_than", "less_than")
        ):
            raise serializers.ValidationError(
                {
                    "alert_when": "Confidence gating requires a derived metric with a static above/below threshold."
                }
            )

        if metric_type == MonitorMetricTypeChoices.DERIVED_METRIC.value:
            from uuid import UUID

            from tracer.models.derived_metric import DerivedMetric

            try:
                metric_id = UUID(str(metric))
            except (ValueError, TypeError) as exc:
                raise serializers.ValidationError(
                    {"metric": "Select a derived metric."}
                ) from exc
            workspace = data.get("workspace") or getattr(
                self.instance, "workspace", None
            )
            if not DerivedMetric.objects.filter(
                pk=metric_id,
                project=project,
                workspace=workspace,
                organization=data.get("organization"),
                deleted=False,
            ).exists():
                raise serializers.ValidationError(
                    {
                        "metric": "Derived metric is not available in this project/workspace."
                    }
                )
            if (
                data.get("threshold_type") != "static"
                or data.get("filters")
                or threshold_metric_value
            ):
                raise serializers.ValidationError(
                    "Derived metrics use static thresholds and the filters frozen into their runs."
                )
            return False

        if metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS.value:
            if not metric:
                raise serializers.ValidationError(
                    {"metric": "Metric is required for evaluation metrics."}
                )
            try:
                custom_eval_config = CustomEvalConfig.objects.using("default").get(
                    id=metric, project=project
                )
            except CustomEvalConfig.DoesNotExist:
                raise serializers.ValidationError(  # noqa: B904
                    {"metric": f"Invalid metric format for '{metric}'."}
                )

            eval_template = custom_eval_config.eval_template
            choices = (
                eval_template.choices if uses_choice_threshold(eval_template) else None
            )
            if choices:
                if threshold_metric_value is None:
                    raise serializers.ValidationError(
                        {
                            "threshold_metric_value": "This field is required for evals with predefined choices."
                        }
                    )
                if str(threshold_metric_value) not in choices:
                    raise serializers.ValidationError(
                        {
                            "threshold_metric_value": f"'{threshold_metric_value}' is not valid. Available choices are: {', '.join(map(str, choices))}"
                        }
                    )
            elif threshold_metric_value is not None:
                if choice_from_row:
                    return True
                raise serializers.ValidationError(
                    {
                        "threshold_metric_value": "This field must be empty for evals without predefined choices."
                    }
                )
        elif metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE.value:
            self._validate_annotation_score(project, metric, threshold_metric_value)
        else:
            if metric or threshold_metric_value:
                raise serializers.ValidationError(
                    f"Metric and threshold_metric_value are not allowed for metric type {metric_type}"
                )
        return False

    def _validate_annotation_score(self, project, metric, threshold_metric_value):
        """A feedback-score monitor names one live annotation label of its own
        project and organization, of a kind with a value: thumbs, numeric,
        star, or categorical with one of its options as the choice."""
        if not metric:
            raise serializers.ValidationError(
                {"metric": "Choose the feedback label to alert on."}
            )
        label = annotation_score_label(project, metric)
        if label is None:
            raise serializers.ValidationError(
                {"metric": "Choose a feedback label of this project."}
            )
        if label.type not in ANNOTATION_SCORE_OUTPUT_TYPES:
            raise serializers.ValidationError(
                {
                    "metric": "Choose a thumbs, numeric, star or categorical label: a text label has no value to alert on."
                }
            )
        if label.type == "categorical":
            options = categorical_label_options(label)
            if threshold_metric_value in (None, ""):
                raise serializers.ValidationError(
                    {
                        "threshold_metric_value": "Choose the option whose share to alert on."
                    }
                )
            if str(threshold_metric_value) not in options:
                raise serializers.ValidationError(
                    {
                        "threshold_metric_value": f"'{threshold_metric_value}' is not valid. Available choices are: {', '.join(options)}"
                    }
                )
        elif threshold_metric_value not in (None, ""):
            raise serializers.ValidationError(
                {
                    "threshold_metric_value": "This field must be empty for labels without options."
                }
            )

    def _validate_filters_for_metric(self, metric_type, filters):
        """A feedback-score monitor reads scores, so it takes no span filter;
        a score source filter belongs to it alone."""
        filters = filters or {}
        if metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE.value:
            if any(filters.get(key) for key in SPAN_FILTER_KEYS):
                raise serializers.ValidationError(
                    {
                        "filters": "Span filters do not apply to feedback score alerts; filter by score source instead."
                    }
                )
        elif filters.get(SCORE_SOURCE_FILTER_KEY) not in (None, ""):
            raise serializers.ValidationError(
                {"filters": "A score source filter applies to feedback score alerts only."}
            )

    def _validate_threshold_type(self, data):
        threshold_type = data.get("threshold_type")
        critical_threshold_value = data.get("critical_threshold_value")
        warning_threshold_value = data.get("warning_threshold_value")
        threshold_operator = data.get("threshold_operator")

        if threshold_type in [
            ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE.value,
            ThresholdCalculationMethodChoices.STATIC.value,
        ]:
            if critical_threshold_value is None:
                raise serializers.ValidationError(
                    "Critical threshold is required for percentage change and static threshold."
                )

            if (
                threshold_operator in ["greater_than", "less_than"]
                and warning_threshold_value is not None
            ):
                if threshold_operator == "greater_than" and not (
                    critical_threshold_value > warning_threshold_value
                ):
                    raise serializers.ValidationError(
                        "Critical threshold must be greater than warning threshold for 'greater_than' operator."
                    )
                if threshold_operator == "less_than" and not (
                    critical_threshold_value < warning_threshold_value
                ):
                    raise serializers.ValidationError(
                        "Critical threshold must be less than warning threshold for 'less_than' operator."
                    )
        elif threshold_type == ThresholdCalculationMethodChoices.ANOMALY_DETECTION.value:
            if (
                critical_threshold_value is not None
                or warning_threshold_value is not None
            ):
                raise serializers.ValidationError(
                    "Critical and warning threshold values are not allowed for anomaly detection."
                )
            multiplier = data.get("anomaly_std_multiplier", 3.0)
            if not (
                isinstance(multiplier, int | float)
                and monitor_anomaly.MIN_STD_MULTIPLIER
                <= multiplier
                <= monitor_anomaly.MAX_STD_MULTIPLIER
            ):
                raise serializers.ValidationError(
                    {
                        "anomaly_std_multiplier": (
                            "Enter a number of standard deviations from "
                            f"{monitor_anomaly.MIN_STD_MULTIPLIER:g} to "
                            f"{monitor_anomaly.MAX_STD_MULTIPLIER:g}."
                        )
                    }
                )
            periods = data.get("anomaly_history_periods", 7)
            if not (
                isinstance(periods, int)
                and not isinstance(periods, bool)
                and monitor_anomaly.MIN_HISTORY_PERIODS
                <= periods
                <= monitor_anomaly.MAX_HISTORY_PERIODS
            ):
                raise serializers.ValidationError(
                    {
                        "anomaly_history_periods": (
                            "Enter a whole number of periods from "
                            f"{monitor_anomaly.MIN_HISTORY_PERIODS} to "
                            f"{monitor_anomaly.MAX_HISTORY_PERIODS}."
                        )
                    }
                )
            cap = monitor_anomaly.max_history_periods(
                period_seconds_for(data.get("metric_type"), data.get("alert_frequency"))
            )
            if periods > cap:
                raise serializers.ValidationError(
                    {
                        "anomaly_history_periods": (
                            f"Enter at most {cap} periods: the history may "
                            f"cover {monitor_anomaly.MAX_HISTORY_DAYS} days."
                        )
                    }
                )

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            values = self._values_if_only_switching_off(data)
            if values is not None:
                self._switching_off_only = True
                return values
            # Ahead of the fields' own checks, so a negative share gets the
            # range sentence rather than the field's minimum.
            self._validate_share_range(data)
        return super().to_internal_value(data)

    def _values_if_only_switching_off(self, data):
        """The request's values when all it does is switch a saved alert off: it
        mutes the alert, and every other value it sends, read as its field reads
        it, is the one the alert holds. Such a request changes no level, so the
        levels are not judged, whatever they are. Otherwise None: switching on,
        or switching off together with any other change, is judged like any
        edit."""
        if self.instance is None or not _switches_off(data):
            return None
        try:
            values = super().to_internal_value(data)
        except serializers.ValidationError:
            return None
        if values.get("is_mute") is not True:
            return None
        if all(
            _same_value(value, self.instance.serializable_value(name))
            for name, value in values.items()
            if name != "is_mute"
        ):
            return values
        return None

    def _validate_share_range(self, data):
        """Refuses a static alert on a share metric with a level outside 0 to 1,
        with the sentence the alert form shows for that metric.

        The alert is judged as it would be saved: a field the request leaves out
        keeps its saved value, so a saved alert with a level outside the range
        cannot be edited until both levels are inside it, though it can always
        be switched off (_values_if_only_switching_off). A percentage change
        alert compares a percent and has no such range.
        """

        def sent_or_saved(name):
            if name in data:
                return data.get(name)
            return getattr(self.instance, name, None)

        message = SHARE_RANGE_MESSAGES.get(str(sent_or_saved("metric_type")))
        static = ThresholdCalculationMethodChoices.STATIC.value
        if message is None or str(sent_or_saved("threshold_type")) != static:
            return
        for name in SHARE_THRESHOLD_FIELDS:
            level = _number_or_none(sent_or_saved(name))
            if level is not None and not 0 <= level <= 1:
                raise serializers.ValidationError(
                    {api_settings.NON_FIELD_ERRORS_KEY: [message]}
                )

    def validate_filters(self, filters):
        if filters:
            if not isinstance(filters, dict):
                raise serializers.ValidationError("Filters must be a dictionary.")

            observation_type = filters.get("observation_type")
            span_attributes_filters = filters.get("span_attributes_filters")

            if observation_type:
                if not isinstance(observation_type, list):
                    raise serializers.ValidationError(
                        {
                            "observation_type": "observation_type filter must be a list of strings."
                        }
                    )

                invalid_types = [
                    t for t in observation_type if t not in OBSERVATION_SPAN_TYPES
                ]
                if invalid_types:
                    raise serializers.ValidationError(
                        {
                            "observation_type": f"Invalid values: {', '.join(invalid_types)}. Allowed values are: {', '.join(OBSERVATION_SPAN_TYPES)}"
                        }
                    )
            if span_attributes_filters:
                filters["span_attributes_filters"] = filter_list_field().run_validation(
                    span_attributes_filters
                )
            if SCORE_SOURCE_FILTER_KEY in filters:
                source = filters[SCORE_SOURCE_FILTER_KEY]
                if source in (None, "", "all"):
                    # Every source: no filter.
                    filters.pop(SCORE_SOURCE_FILTER_KEY)
                elif not isinstance(source, str) or source.lower() not in SCORE_SOURCES:
                    raise serializers.ValidationError(
                        {
                            SCORE_SOURCE_FILTER_KEY: f"Invalid score source. Allowed values are: all, {', '.join(SCORE_SOURCES)}"
                        }
                    )
                else:
                    filters[SCORE_SOURCE_FILTER_KEY] = source.lower()
        return filters

    def validate(self, data):
        validated_data = super().validate(data)
        environment = validated_data.get(
            "dynatrace_environment_url", getattr(self.instance, "dynatrace_environment_url", None)
        )
        saved_environment = getattr(self.instance, "dynatrace_environment_url", None)
        if (environment and environment != saved_environment
                and not validated_data.get("dynatrace_api_token")):
            # Never forward a concealed saved credential to an edited destination.
            raise serializers.ValidationError({
                "dynatrace_api_token": "Supply a new API token when changing the Dynatrace environment."
            })
        if "dynatrace_environment_url" in validated_data and not environment:
            validated_data["dynatrace_api_token"] = None
        token = validated_data.get(
            "dynatrace_api_token", getattr(self.instance, "dynatrace_api_token", None)
        )
        if environment and not token:
            raise serializers.ValidationError({"dynatrace_api_token": "A Dynatrace API token is required."})

        # An anomaly monitor has no levels: switching to it drops saved ones.
        if (
            validated_data.get("threshold_type")
            == ThresholdCalculationMethodChoices.ANOMALY_DETECTION.value
        ):
            validated_data.setdefault("critical_threshold_value", None)
            validated_data.setdefault("warning_threshold_value", None)

        # For partial updates, we need to combine the instance data with the incoming data
        if self.instance:
            full_data = self.instance.__dict__.copy()
            full_data.update(validated_data)
            # Ensure related fields are objects for validation
            if "project" in validated_data:
                full_data["project"] = validated_data["project"]
            else:
                full_data["project"] = self.instance.project
            if "organization" in validated_data:
                full_data["organization"] = validated_data["organization"]
            else:
                full_data["organization"] = self.instance.organization
        else:
            full_data = validated_data

        project = full_data.get("project")
        organization = full_data.get("organization")
        name = full_data.get("name")
        filters = full_data.get("filters")

        self._validate_project_organization(project, organization)
        self._validate_unique_name(project, name)
        # A scoring-eval alert saved before scoring evals stopped taking a
        # choice can still carry one. The client no longer sends it, so on an
        # update it only reaches validation from the row: drop it instead of
        # failing every unrelated edit. A choice the request sends is still
        # validated.
        choice_from_row = (
            self.instance is not None and "threshold_metric_value" not in data
        )
        if self._validate_metric_type(full_data, choice_from_row=choice_from_row):
            validated_data["threshold_metric_value"] = None
        self._validate_filters_for_metric(full_data.get("metric_type"), filters)
        # A request that only switches a saved alert off changes no level, so
        # the levels are not judged here either, whatever their order.
        if not self._switching_off_only:
            self._validate_threshold_type(full_data)
        if "filters" in validated_data and filters:
            validated_data["filters"] = self.validate_filters(filters)

        return validated_data

    def update(self, instance, validated_data):
        if instance.threshold_rule == ThresholdRuleChoices.EARLIER and (
            self._changes_a_threshold(instance, validated_data)
        ):
            validated_data["threshold_rule"] = ThresholdRuleChoices.CURRENT.value
        return super().update(instance, validated_data)

    def _changes_a_threshold(self, instance, validated_data) -> bool:
        """True when the request sets a threshold field to a new value.

        Only fields the request sent count: a value ``validate`` sets itself
        (a stale choice it drops) is no edit. A field sent unchanged is no
        edit either, since the edit form sends every field.
        """
        sent = self.initial_data
        return any(
            name in sent
            and name in validated_data
            and _stored_value(validated_data[name])
            != _stored_value(getattr(instance, name))
            for name in THRESHOLD_RULE_FIELDS
        )


class UserAlertMonitorBulkSelectionFilterSerializer(serializers.Serializer):
    """List filters a ``select_all`` bulk action applies, as the list does."""

    # Not trimmed: the list reads these query parameters as sent, so a bulk
    # action must match the same rows the list showed.
    search_text = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False
    )
    project_id = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )
    status = serializers.ListField(
        child=serializers.ChoiceField(choices=["triggered", "healthy"]),
        required=False,
        default=list,
    )
    metric_type = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False), required=False, default=list
    )


class UserAlertMonitorBulkMuteRequestSerializer(
    StrictInputSerializer, UserAlertMonitorBulkSelectionFilterSerializer
):
    ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )
    is_mute = serializers.BooleanField(required=False, default=True)
    select_all = serializers.BooleanField(required=False, default=False)
    exclude_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )


class UserAlertMonitorPreviewGraphSerializer(UserAlertMonitorSerializer):
    name = serializers.CharField(required=False, allow_blank=True)


class UserAlertMonitorThresholdPreviewPointSerializer(serializers.Serializer):
    timestamp = serializers.DateTimeField()
    end_timestamp = serializers.DateTimeField()
    value = serializers.FloatField(allow_null=True)
    critical_threshold = serializers.FloatField(allow_null=True)
    warning_threshold = serializers.FloatField(allow_null=True)
    status = serializers.ChoiceField(
        choices=("healthy", "warning", "critical", "insufficient_data")
    )


class UserAlertMonitorThresholdPreviewResultSerializer(serializers.Serializer):
    series = UserAlertMonitorThresholdPreviewPointSerializer(many=True)
    fired_buckets = UserAlertMonitorThresholdPreviewPointSerializer(many=True)
    fire_count = serializers.IntegerField(min_value=0)
    bucket_count = serializers.IntegerField(min_value=0)
    evaluated_count = serializers.IntegerField(min_value=0)
    window_start = serializers.DateTimeField()
    window_end = serializers.DateTimeField()
    window_limited = serializers.BooleanField()
    interval_minutes = serializers.IntegerField(min_value=5)
    reason = serializers.ChoiceField(
        choices=("interval_exceeds_window", "anomaly_not_supported"), required=False
    )


class UserAlertMonitorThresholdPreviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = UserAlertMonitorThresholdPreviewResultSerializer()


class UserAlertMonitorGraphPointSerializer(serializers.Serializer):
    """One bucket from a saved or preview monitor graph."""

    timestamp = serializers.CharField()
    value = serializers.FloatField()


class UserAlertMonitorAlertBarPointSerializer(serializers.Serializer):
    """One threshold-status interval from a percentage-change graph."""

    start_timestamp = serializers.CharField()
    end_timestamp = serializers.CharField()
    status = serializers.ChoiceField(
        choices=("healthy", "warning", "critical", "insufficient_data")
    )


class UserAlertMonitorPercentageGraphResultSerializer(serializers.Serializer):
    graph_data = UserAlertMonitorGraphPointSerializer(many=True)
    alert_bar_data = UserAlertMonitorAlertBarPointSerializer(many=True)


_MONITOR_GRAPH_POINT_SCHEMA = {
    "type": "object",
    "required": ["timestamp", "value"],
    "properties": {
        "timestamp": {"type": "string"},
        "value": {"type": "number"},
    },
    "additionalProperties": False,
}
_MONITOR_ALERT_BAR_POINT_SCHEMA = {
    "type": "object",
    "required": ["start_timestamp", "end_timestamp", "status"],
    "properties": {
        "start_timestamp": {"type": "string"},
        "end_timestamp": {"type": "string"},
        "status": {
            "type": "string",
            "enum": ["healthy", "warning", "critical", "insufficient_data"],
        },
    },
    "additionalProperties": False,
}
_STATIC_MONITOR_GRAPH_RESULT_SCHEMA = {
    "type": "array",
    "items": _MONITOR_GRAPH_POINT_SCHEMA,
}
_PERCENTAGE_MONITOR_GRAPH_RESULT_SCHEMA = {
    "type": "object",
    "required": ["graph_data", "alert_bar_data"],
    "properties": {
        "graph_data": _STATIC_MONITOR_GRAPH_RESULT_SCHEMA,
        "alert_bar_data": {
            "type": "array",
            "items": _MONITOR_ALERT_BAR_POINT_SCHEMA,
        },
    },
    "additionalProperties": False,
}


class UserAlertMonitorGraphResultField(serializers.JSONField):
    """Validate both legacy monitor graph result shapes.

    Swagger 2.0 has no native ``oneOf``. The standard schema documents the
    structured percentage-change result, while ``x-one-of`` preserves the full
    static-array/percentage-object union for contract-aware consumers.
    """

    class Meta:
        swagger_schema_fields = {
            **_PERCENTAGE_MONITOR_GRAPH_RESULT_SCHEMA,
            "description": (
                "Static monitors return an array of graph points; percentage-change "
                "monitors return graph_data and alert_bar_data arrays."
            ),
            "x-one-of": [
                _STATIC_MONITOR_GRAPH_RESULT_SCHEMA,
                _PERCENTAGE_MONITOR_GRAPH_RESULT_SCHEMA,
            ],
        }

    def to_internal_value(self, data):
        if isinstance(data, list):
            serializer = UserAlertMonitorGraphPointSerializer(data=data, many=True)
        elif isinstance(data, dict):
            serializer = UserAlertMonitorPercentageGraphResultSerializer(data=data)
        else:
            raise serializers.ValidationError(
                "Expected static graph points or a percentage-change graph object."
            )
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def to_representation(self, value):
        if isinstance(value, list):
            return UserAlertMonitorGraphPointSerializer(value, many=True).data
        return UserAlertMonitorPercentageGraphResultSerializer(value).data


class UserAlertMonitorGraphResponseSerializer(serializers.Serializer):
    """GeneralMethods success envelope for monitor graph endpoints."""

    status = serializers.BooleanField(default=True)
    result = UserAlertMonitorGraphResultField()


class UserAlertMonitorLogSerializer(serializers.ModelSerializer):
    resolved_by = UserSerializer(read_only=True)

    class Meta:
        model = UserAlertMonitorLog
        exclude = ["deleted_at", "deleted", "alert", "updated_at"]


class UserAlertMonitorLogWriteSerializer(serializers.ModelSerializer):
    alert = serializers.PrimaryKeyRelatedField(queryset=UserAlertMonitor.objects.none())
    resolved_by = UserSerializer(read_only=True)

    class Meta:
        model = UserAlertMonitorLog
        fields = [
            "id",
            "alert",
            "type",
            "message",
            "resolved",
            "resolved_at",
            "resolved_by",
            "link",
            "time_window_start",
            "time_window_end",
            "created_at",
        ]
        read_only_fields = ["id", "created_at", "resolved_by"]


class UserAlertMonitorLogWriteRequestSerializer(StrictInputSerializer):
    alert = serializers.UUIDField()
    type = serializers.ChoiceField(choices=AlertTypeChoices.choices)
    message = serializers.CharField()
    resolved = serializers.BooleanField(required=False, default=False)
    resolved_at = serializers.DateTimeField(required=False, allow_null=True)
    link = serializers.URLField(required=False, allow_blank=True, allow_null=True)
    time_window_start = serializers.DateTimeField(required=False, allow_null=True)
    time_window_end = serializers.DateTimeField(required=False, allow_null=True)


class UserAlertMonitorLogWriteResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    alert = serializers.UUIDField()
    type = serializers.ChoiceField(choices=AlertTypeChoices.choices)
    message = serializers.CharField()
    resolved = serializers.BooleanField()
    resolved_at = serializers.DateTimeField(required=False, allow_null=True)
    resolved_by = UserSerializer(required=False, allow_null=True)
    link = serializers.URLField(required=False, allow_blank=True, allow_null=True)
    time_window_start = serializers.DateTimeField(required=False, allow_null=True)
    time_window_end = serializers.DateTimeField(required=False, allow_null=True)
    created_at = serializers.DateTimeField()


class UserAlertMonitorLogResolveRequestSerializer(StrictInputSerializer):
    log_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )
    select_all = serializers.BooleanField(required=False, default=False)
    exclude_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )


class UserAlertMonitorLogResolveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = serializers.CharField()


class UserAlertMonitorReadSerializer(UserAlertMonitorSerializer):
    """Documented monitor read shape: write-only delivery credentials omitted.

    Swagger 2 shares one definition between request and response, so monitor
    read responses are documented with this separate, credential-free shape.
    """

    class Meta(UserAlertMonitorSerializer.Meta):
        ref_name = "UserAlertMonitorRead"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in MONITOR_CREDENTIAL_FIELDS:
            self.fields.pop(field, None)


class UserAlertMonitorDuplicateDefinitionSerializer(
    StrictInputMixin, UserAlertMonitorSerializer
):
    """A fresh form definition, not a partial update of the source monitor.

    Reuse create validation (including scoped projects), but accept only form
    fields. Ownership and the current threshold rule are set by the server.
    """

    organization = serializers.UUIDField(required=False)

    class Meta(UserAlertMonitorSerializer.Meta):
        fields = (
            "name", "organization", "project", "metric_type", "metric",
            "threshold_type", "threshold_operator", "threshold_metric_value",
            "critical_threshold_value", "warning_threshold_value",
            "alert_frequency", "auto_threshold_time_window", "filters", "is_mute",
            "notification_emails", "slack_notes", "slack_webhook_url",
            "webhook_url", "pagerduty_routing_key",
            "dynatrace_environment_url", "dynatrace_api_token",
        )

    def validate(self, data):
        organization = caller_organization(self.context["request"])
        if organization is None or data.get("organization", organization.pk) != organization.pk:
            raise serializers.ValidationError({"organization": "Invalid organization."})
        data["organization"] = organization
        return super().validate(data)


class UserAlertMonitorDuplicateSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(max_length=255)
    # Validate after resolving the scoped source, with request-local relation
    # querysets. Omitting this preserves the legacy copy-definition contract.
    # JSONField, not DictField: a definition carries numbers, lists, booleans
    # and objects, so its documented values must not be typed as strings.
    definition = serializers.JSONField(
        required=False,
        help_text=(
            "Complete new monitor form definition, validated like create and using "
            "the current threshold rule. Omitted delivery credentials are copied "
            "from the source; blank credentials clear them. Without this field, "
            "copy the source definition and its saved threshold rule."
        ),
    )


    def validate_definition(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be an object.")
        return value


class UserAlertMonitorDuplicateResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    message = serializers.CharField()


class UserAlertMonitorDuplicateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = UserAlertMonitorDuplicateResultSerializer()


class UserAlertMonitorMetricOptionSerializer(serializers.Serializer):
    id = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    metric_type = serializers.CharField(read_only=True)
    output_type = serializers.CharField(read_only=True, allow_blank=True)
    choices = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        required=False,
        help_text="A categorical feedback label's options; absent for other metrics.",
    )


class UserAlertMonitorMetricOptionsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = UserAlertMonitorMetricOptionSerializer(many=True, read_only=True)


class UserAlertMonitorDetailSerializer(
    ThresholdWordsMixin, MonitorDeliveryCredentialsSerializer
):
    metric_name = serializers.SerializerMethodField()
    created_by = UserSerializer(read_only=True)

    class Meta:
        model = UserAlertMonitor
        # fields = "__all__"
        exclude = ["deleted_at", "deleted", "organization", "logs", "dynatrace_api_token"]
        extra_kwargs = MonitorDeliveryCredentialsSerializer.Meta.extra_kwargs

    def get_metric_name(self, obj):
        if obj.metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS.value:
            if obj.metric:
                eval_config = (
                    CustomEvalConfig.objects.filter(
                        id=obj.metric,
                        project=obj.project,
                        deleted=False,
                    )
                    .select_related("eval_template")
                    .first()
                )
                if eval_config:
                    metric_name = eval_config.name or eval_config.eval_template.name
                    if obj.threshold_metric_value and uses_choice_threshold(
                        eval_config.eval_template
                    ):
                        metric_name += f" ({obj.threshold_metric_value})"
                    return metric_name
                return "Invalid Eval"
        if obj.metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE.value:
            return annotation_score_metric_name(obj)
        return obj.get_metric_type_display()


class MetricDetailSerializer(serializers.ModelSerializer):
    output_type = serializers.SerializerMethodField()

    class Meta:
        model = CustomEvalConfig
        fields = ["id", "name", "output_type"]

    def get_output_type(self, obj):
        return obj.eval_template.config.get("output")


class FetchGraphMetricConfigField(serializers.Field):
    def to_internal_value(self, data):
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError as exc:
                raise serializers.ValidationError(
                    "req_data_config must be valid JSON."
                ) from exc
        if not isinstance(data, dict):
            raise serializers.ValidationError("req_data_config must be an object.")
        if "type" not in data:
            raise serializers.ValidationError("req_data_config.type is required.")
        if data["type"] not in ("EVAL", "SYSTEM_METRIC", "SYSTEM_METRICS"):
            raise serializers.ValidationError(
                "req_data_config.type must be EVAL, SYSTEM_METRIC, or SYSTEM_METRICS."
            )
        return data

    def to_representation(self, value):
        return value


class FetchGraphSerializer(StrictInputSerializer):
    interval = serializers.CharField()
    filters = filter_list_query_param_field(required=False, default=list)
    property = serializers.CharField(
        required=False, allow_blank=True, default="average"
    )
    req_data_config = FetchGraphMetricConfigField()
    project_id = serializers.UUIDField()
    allow_sampled = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Deprecated compatibility parameter; accepted but ignored. "
            "Aggregate graph results are always exact."
        ),
    )
    refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Recompute and atomically replace the last complete exact result.",
    )


_FETCH_GRAPH_POINT_SCHEMA = {
    "type": "object",
    "required": ["timestamp", "value"],
    "properties": {
        "timestamp": {"type": "string"},
        "value": {"type": "number", "x-nullable": True},
        "primary_traffic": {"type": "number"},
        "error_rate": {"type": "number", "x-nullable": True},
        **{
            key: {"type": "integer", "minimum": 0}
            for key in (
                "count",
                "scored_count",
                "unscored_count",
                "completed_count",
                "error_count",
                "pending_count",
                "running_count",
                "skipped_count",
                "failed_count",
            )
        },
    },
    "additionalProperties": True,
}
_FETCH_GRAPH_METADATA_PROPERTIES = {
    "query_complete": {"type": "boolean"},
    "query_status": {
        "type": "string",
        "enum": ["complete", "pending", "sampled", "degraded"],
    },
    "query_sampled": {"type": "boolean"},
    "query_refreshing": {"type": "boolean"},
    "query_exact": {"type": "boolean"},
    "query_provenance": {"type": "string"},
    "query_count": {"type": "integer"},
    "query_elapsed_ms": {"type": "number"},
    "query_rows_returned": {"type": "integer"},
}
_FETCH_GRAPH_METRIC_STATISTIC_SCHEMA = {
    "type": "string",
    "enum": list(OBSERVE_GRAPH_METRIC_STATISTIC_CHOICES),
}


def _fetch_graph_series_schema(*, nullable=False):
    return {
        "type": "object",
        "required": ["data", "query_complete", "query_status", "query_sampled"],
        "properties": {
            "metric_name": {"type": "string"},
            "id": {"type": "string"},
            "name": {"type": "string"},
            # System-metric series only; latency is always "mean".
            "metric_statistic": _FETCH_GRAPH_METRIC_STATISTIC_SCHEMA,
            "data": {
                "type": "array",
                "items": _fetch_graph_point_schema(nullable=nullable),
            },
            **_FETCH_GRAPH_METADATA_PROPERTIES,
        },
    }


def _fetch_graph_point_schema(*, nullable=False):
    return {
        "type": "object",
        "required": ["timestamp", "value"],
        "properties": {
            "timestamp": {"type": "string"},
            "value": {"type": "number", **({"x-nullable": True} if nullable else {})},
            "primary_traffic": {"type": "number"},
        },
        "additionalProperties": True,
    }


_FETCH_GRAPH_METADATA_PROPERTIES = {
    "query_complete": {"type": "boolean"},
    "query_status": {
        "type": "string",
        "enum": ["complete", "pending", "sampled", "degraded"],
    },
    "query_sampled": {"type": "boolean"},
    "query_refreshing": {"type": "boolean"},
    "query_exact": {"type": "boolean"},
    "query_provenance": {"type": "string"},
    "query_count": {"type": "integer"},
    "query_elapsed_ms": {"type": "number"},
    "query_rows_returned": {"type": "integer"},
}
_FETCH_GRAPH_METRIC_STATISTIC_SCHEMA = {
    "type": "string",
    "enum": ["count", "sum", "mean", "percentage"],
}


def _fetch_graph_series_schema(*, nullable=False):
    return {
        "type": "object",
        "required": ["data", "query_complete", "query_status", "query_sampled"],
        "properties": {
            "metric_name": {"type": "string"},
            "id": {"type": "string"},
            "name": {"type": "string"},
            "metric_statistic": _FETCH_GRAPH_METRIC_STATISTIC_SCHEMA,
            "data": {
                "type": "array",
                "items": _fetch_graph_point_schema(nullable=nullable),
            },
            **_FETCH_GRAPH_METADATA_PROPERTIES,
        },
    }


_FETCH_ALL_SYSTEM_METRICS_SCHEMA = {
    "type": "object",
    "required": [
        "latency",
        "tokens",
        "cost",
        "traffic",
        "query_complete",
        "query_status",
        "query_sampled",
    ],
    "properties": {
        **{
            metric: {"type": "array", "items": _fetch_graph_point_schema()}
            for metric in ("latency", "tokens", "cost", "traffic")
        },
        "system_metric_statistics": {
            "type": "object",
            "additionalProperties": _FETCH_GRAPH_METRIC_STATISTIC_SCHEMA,
        },
        **_FETCH_GRAPH_METADATA_PROPERTIES,
    },
    "additionalProperties": True,
}
# A populated evaluation bucket can have traffic but no resolved verdict.
_FETCH_NULLABLE_SERIES_SCHEMA = _fetch_graph_series_schema(nullable=True)
_FETCH_EVAL_GRAPH_SERIES_SCHEMA = {
    "type": "array",
    "items": _FETCH_NULLABLE_SERIES_SCHEMA,
}


class FetchGraphResultField(serializers.JSONField):
    """Document the three legacy chart result branches without changing the wire."""

    class Meta:
        swagger_schema_fields = {
            **_FETCH_NULLABLE_SERIES_SCHEMA,
            "description": (
                "A single system-metric series, an all-system-metrics bundle, "
                "or an array of evaluation series."
            ),
            "x-one-of": [
                _fetch_graph_series_schema(),
                _FETCH_ALL_SYSTEM_METRICS_SCHEMA,
                _FETCH_EVAL_GRAPH_SERIES_SCHEMA,
            ],
        }

    def to_internal_value(self, data):
        if not isinstance(data, (dict, list)):
            raise serializers.ValidationError(
                "Expected a graph series, metrics bundle, or evaluation-series array."
            )
        return data

    def to_representation(self, value):
        return value


class FetchGraphResponseSerializer(serializers.Serializer):
    """GeneralMethods success envelope for the legacy charts graph union."""

    status = serializers.BooleanField(default=True)
    result = FetchGraphResultField()

import json
import math
import re

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from accounts.serializers.user import UserSerializer
from tfc.utils.api_serializers import (
    ApiErrorObjectSerializer,
    ApiErrorResponseSerializer,
)
from tfc.utils.email_fields import IDNAEmailField
from tfc.utils.serializer_fields import JsonValueField
from tfc.utils.ssrf_guard import SsrfBlocked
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
    mask_delivery_credential,
)
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.serializers.filters import (
    OBSERVE_GRAPH_METRIC_STATISTIC_CHOICES,
    StrictInputSerializer,
    filter_list_field,
    filter_list_query_param_field,
)
from tracer.services.feedback_score_alerts import (
    SCORE_SOURCES,
    alert_label,
    label_options,
)
from tracer.utils.monitor import (
    TOPIC_METRIC_TYPES,
    monitor_eval_output,
    uses_choice_threshold,
)
from tracer.utils.monitor_anomaly import (
    MAX_HISTORY_PERIODS,
    MAX_STD_MULTIPLIER,
    MIN_HISTORY_PERIODS,
    MIN_STD_MULTIPLIER,
)
from tracer.validators import validate_slack_webhook_url

OBSERVATION_SPAN_TYPES = [t[0] for t in ObservationSpan.OBSERVATION_SPAN_TYPES]

CHOOSE_FEEDBACK_LABEL = "Choose a feedback label of this project."

# What a topic alert watches is its topic (``metric``), its condition
# (``filters``) and a threshold in that condition's unit. Only the topic alert
# API writes the three together; one saved without them would never fire.
TOPIC_RULE_FIELDS = frozenset(
    {
        "project",
        "metric_type",
        "metric",
        "threshold_metric_value",
        "threshold_type",
        "threshold_operator",
        "critical_threshold_value",
        "warning_threshold_value",
        "filters",
    }
)
SET_ON_TOPIC_PAGE = "A topic alert is added and changed on its topic page."

# The fields that say what an anomaly alert watches and how. A change of any of
# them makes what the last check found meaningless, so the alert learns again.
ANOMALY_RULE_FIELDS = (
    "project",
    "metric_type",
    "metric",
    "threshold_metric_value",
    "threshold_type",
    "threshold_operator",
    "alert_frequency",
    "anomaly_std_multiplier",
    "anomaly_history_periods",
    "filters",
)


def feedback_metric_name(monitor) -> str:
    """What a feedback score alert watches: its label and, for a categorical
    one, the option. An alert saved without a label says that it has none."""
    label = (
        alert_label(monitor.project, monitor.organization, monitor.metric)
        if monitor.metric and monitor.project
        else None
    )
    if label is None:
        return "Feedback score (no label chosen)"
    option = monitor.threshold_metric_value
    return f"{label.name} ({option})" if option else label.name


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
    eval_template_id = serializers.UUIDField(
        required=False,
        help_text="Only evaluation monitors on a config of this eval template.",
    )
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
    threshold_type = serializers.ChoiceField(
        choices=ThresholdCalculationMethodChoices.choices
    )
    threshold_rule = serializers.ChoiceField(choices=ThresholdRuleChoices.choices)
    # Not required: a page loaded from this build may still ask an older server.
    threshold_operator = serializers.CharField(required=False)
    critical_threshold_value = serializers.FloatField(required=False, allow_null=True)
    warning_threshold_value = serializers.FloatField(required=False, allow_null=True)
    project_id = serializers.UUIDField(required=False, allow_null=True)
    project_name = serializers.CharField(required=False, allow_null=True)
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


PCT_ORDER_MESSAGE = (
    "Critical threshold must be greater than warning threshold "
    "for percentage change: critical is the larger change."
)
_THRESHOLD_ORDER_FIELDS = frozenset(
    {
        "threshold_type",
        "threshold_operator",
        "critical_threshold_value",
        "warning_threshold_value",
    }
)


class UserAlertMonitorSerializer(serializers.ModelSerializer):
    project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.filter(trace_type="observe"), required=True
    )
    name = serializers.CharField(required=True)
    metric_name = serializers.SerializerMethodField()
    # Switching from email to webhook explicitly clears the email channel.
    notification_emails = serializers.ListField(
        child=IDNAEmailField(), required=False, allow_empty=True
    )
    slack_webhook_url = serializers.URLField(
        max_length=200, required=False, allow_null=True, allow_blank=True
    )
    webhook_url = serializers.URLField(
        max_length=200, required=False, allow_null=True, allow_blank=True
    )
    pagerduty_routing_key = serializers.CharField(
        max_length=255, required=False, allow_null=True, allow_blank=True
    )
    dynatrace_api_token = serializers.CharField(
        max_length=255, required=False, allow_null=True, allow_blank=True
    )
    slack_configured = serializers.SerializerMethodField()
    webhook_configured = serializers.SerializerMethodField()
    pagerduty_configured = serializers.SerializerMethodField()
    dynatrace_configured = serializers.SerializerMethodField()

    def build_standard_field(self, field_name, model_field):
        if field_name in ("slack_webhook_url", "webhook_url"):
            return serializers.URLField, {
                "required": False,
                "allow_blank": True,
                "allow_null": True,
                "max_length": 200,
            }
        if field_name in ("pagerduty_routing_key", "dynatrace_api_token"):
            return serializers.CharField, {
                "required": False,
                "allow_blank": True,
                "allow_null": True,
                "max_length": 255,
            }
        return super().build_standard_field(field_name, model_field)

    class Meta:
        model = UserAlertMonitor
        fields = "__all__"
        extra_kwargs = {
            "slack_webhook_url": {"validators": [validate_slack_webhook_url]},
            # Read-only drops the model's blank=True; "" means not checked yet.
            "last_evaluation_state": {"allow_blank": True},
            "anomaly_std_multiplier": {
                "min_value": MIN_STD_MULTIPLIER,
                "max_value": MAX_STD_MULTIPLIER,
            },
            "anomaly_history_periods": {
                "min_value": MIN_HISTORY_PERIODS,
                "max_value": MAX_HISTORY_PERIODS,
            },
        }
        read_only_fields = (
            "last_checked_at",
            # What the worker judged, never what a client says it did.
            "last_evaluation_state",
            "last_evaluation_at",
            "last_derived_run_id",
            "logs",
            "deleted",
            "deleted_at",
        )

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
            return feedback_metric_name(obj)
        return obj.get_metric_type_display()

    def _secret_source(self) -> UserAlertMonitor | None:
        """Row a masked or blank secret resolves from: the edited row, or a duplicate's source."""
        return self.instance or self.context.get("secret_source")

    def _reject_masked_on_create(self, value):
        if self.instance is None and isinstance(value, str) and "****" in value:
            raise serializers.ValidationError(
                "Enter the full value. A masked value cannot be saved."
            )
        return value

    def _same_dynatrace_environment(self, source: UserAlertMonitor) -> bool:
        raw = getattr(self, "initial_data", None)
        if not isinstance(raw, dict):
            return False

        def normalise(url) -> str:
            return str(url or "").strip().rstrip("/")

        stored = normalise(source.dynatrace_environment_url)
        return (
            bool(stored) and normalise(raw.get("dynatrace_environment_url")) == stored
        )

    def validate_webhook_url(self, value):
        if value:
            source = self._secret_source()
            if (
                source is not None
                and isinstance(value, str)
                and "****" in value
                and value == mask_delivery_credential(source.webhook_url)
            ):
                return source.webhook_url
            self._reject_masked_on_create(value)
            try:
                validate_webhook_url(value)
            except SsrfBlocked as error:
                raise serializers.ValidationError(str(error)) from None
        return value

    def _is_switching_channel_away_from(self, field_name: str) -> bool:
        raw = getattr(self, "initial_data", None)
        if not isinstance(raw, dict):
            return False
        if field_name == "dynatrace_api_token":
            if (
                "dynatrace_environment_url" in raw
                and not str(raw.get("dynatrace_environment_url") or "").strip()
            ):
                return True
        other_channels = (
            "notification_emails",
            "slack_webhook_url",
            "webhook_url",
            "pagerduty_routing_key",
            "dynatrace_environment_url",
        )
        for other in other_channels:
            if other == field_name:
                continue
            # A duplicate keeping Dynatrace sends the token's own URL with it.
            if (
                self.instance is None
                and field_name == "dynatrace_api_token"
                and other == "dynatrace_environment_url"
            ):
                continue
            other_val = raw.get(other)
            if isinstance(other_val, list) and len(other_val) > 0:
                return True
            if isinstance(other_val, str) and other_val.strip():
                return True
        return False

    def _preserve_existing_secret_on_masked_or_blank_patch(
        self, field_name: str, value
    ):
        source = self._secret_source()
        if source is None:
            return value
        # A token belongs to its environment: a copy aimed elsewhere must send its own.
        if (
            self.instance is None
            and field_name == "dynatrace_api_token"
            and not self._same_dynatrace_environment(source)
        ):
            return value
        stored = getattr(source, field_name, None)
        if not stored:
            return value
        if (
            isinstance(value, str)
            and "****" in value
            and value == mask_delivery_credential(stored)
        ):
            return stored
        if self.partial:
            raw_initial = (
                self.initial_data.get(field_name)
                if isinstance(getattr(self, "initial_data", None), dict)
                else value
            )
            if raw_initial is None or (
                isinstance(raw_initial, str)
                and raw_initial != ""
                and not raw_initial.strip()
            ):
                return stored
        if self.partial or self.instance is None:
            if (
                field_name in ("pagerduty_routing_key", "dynatrace_api_token")
                and value == ""
                and not self._is_switching_channel_away_from(field_name)
            ):
                return stored
        return value

    def validate_slack_webhook_url(self, value):
        if value:
            source = self._secret_source()
            if (
                source is not None
                and isinstance(value, str)
                and "****" in value
                and value == mask_delivery_credential(source.slack_webhook_url)
            ):
                return source.slack_webhook_url
            self._reject_masked_on_create(value)
            try:
                validate_webhook_url(value)
            except SsrfBlocked as error:
                raise serializers.ValidationError(str(error)) from None
        return value

    def validate_pagerduty_routing_key(self, value):
        return self._reject_masked_on_create(
            self._preserve_existing_secret_on_masked_or_blank_patch(
                "pagerduty_routing_key", value
            )
        )

    def validate_dynatrace_api_token(self, value):
        return self._reject_masked_on_create(
            self._preserve_existing_secret_on_masked_or_blank_patch(
                "dynatrace_api_token", value
            )
        )

    def get_slack_configured(self, obj) -> bool:
        return bool(getattr(obj, "slack_webhook_url", None))

    def get_webhook_configured(self, obj) -> bool:
        return bool(getattr(obj, "webhook_url", None))

    def get_pagerduty_configured(self, obj) -> bool:
        return bool(getattr(obj, "pagerduty_routing_key", None))

    def get_dynatrace_configured(self, obj) -> bool:
        return bool(getattr(obj, "dynatrace_api_token", None))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        for field_name in (
            "slack_webhook_url",
            "webhook_url",
            "pagerduty_routing_key",
            "dynatrace_api_token",
        ):
            if data.get(field_name):
                data[field_name] = mask_delivery_credential(data[field_name])
        return data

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
            if monitor_eval_output(eval_template) is None:
                raise serializers.ValidationError(
                    {"metric": "This evaluation output is not supported for alerts."}
                )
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
            label = (
                alert_label(project, data.get("organization"), metric)
                if metric and project
                else None
            )
            if label is None:
                raise serializers.ValidationError({"metric": CHOOSE_FEEDBACK_LABEL})
            options = label_options(label)
            if options and threshold_metric_value not in options:
                raise serializers.ValidationError(
                    {
                        "threshold_metric_value": "Choose one of the label's options: "
                        f"{', '.join(options)}."
                    }
                )
            if not options and threshold_metric_value:
                if choice_from_row:
                    return True
                raise serializers.ValidationError(
                    {"threshold_metric_value": "This label has no options to choose."}
                )
        else:
            if metric or threshold_metric_value:
                raise serializers.ValidationError(
                    f"Metric and threshold_metric_value are not allowed for metric type {metric_type}"
                )
        return False

    def _validate_threshold_type(self, data, *, check_order: bool = True):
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
                check_order
                and threshold_operator in ["greater_than", "less_than"]
                and warning_threshold_value is not None
            ):
                if (
                    threshold_type
                    == ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE.value
                ):
                    if not (critical_threshold_value > warning_threshold_value):
                        raise serializers.ValidationError(PCT_ORDER_MESSAGE)
                elif threshold_operator == "greater_than" and not (
                    critical_threshold_value > warning_threshold_value
                ):
                    raise serializers.ValidationError(
                        "Critical threshold must be greater than warning threshold for 'greater_than' operator."
                    )
                elif threshold_operator == "less_than" and not (
                    critical_threshold_value < warning_threshold_value
                ):
                    raise serializers.ValidationError(
                        "Critical threshold must be less than warning threshold for 'less_than' operator."
                    )

    def validate_dynatrace_environment_url(self, value):
        if not value:
            return value
        value = value.strip().rstrip("/")
        source = self._secret_source()
        stored = getattr(source, "dynatrace_environment_url", None) or ""
        if value == stored.rstrip("/"):
            return stored
        try:
            # The API token goes along with every alert, so never over plain HTTP.
            validate_webhook_url(value, https_only=True)
        except SsrfBlocked:
            raise serializers.ValidationError(
                "Enter the https:// address of a public Dynatrace environment."
            ) from None
        return value

    def _validate_dynatrace(self, data, full_data):
        """Both the address and the token, or neither: with one of them the
        alert would be saved and never sent. A new address needs its token
        typed again, so a saved token never goes to an address its owner did
        not choose."""
        if not {"dynatrace_environment_url", "dynatrace_api_token"} & set(data):
            return
        url = full_data.get("dynatrace_environment_url")
        token = full_data.get("dynatrace_api_token")
        if token and not url:
            raise serializers.ValidationError(
                {"dynatrace_environment_url": "Enter the environment URL."}
            )
        if url and not token:
            raise serializers.ValidationError(
                {"dynatrace_api_token": "Enter the API token."}
            )
        stored_url = getattr(self.instance, "dynatrace_environment_url", None)
        raw = getattr(self, "initial_data", None)
        typed = raw.get("dynatrace_api_token") if isinstance(raw, dict) else None
        token_typed = isinstance(typed, str) and typed.strip() and "****" not in typed
        if url and stored_url and url != stored_url and not token_typed:
            raise serializers.ValidationError(
                {
                    "dynatrace_api_token": "Enter the API token again: the "
                    "environment URL has changed."
                }
            )

    @staticmethod
    def _validate_feedback_filters(filters):
        """Scores are not spans: a span filter would be saved and ignored."""
        if any(v for k, v in (filters or {}).items() if k != SCORE_SOURCE_FILTER_KEY):
            raise serializers.ValidationError(
                {
                    "filters": "A feedback score alert can only be filtered by who "
                    "gave the score."
                }
            )

    def validate_filters(self, filters):
        if filters:
            if not isinstance(filters, dict):
                raise serializers.ValidationError("Filters must be a dictionary.")

            source = filters.get(SCORE_SOURCE_FILTER_KEY)
            if source and source not in SCORE_SOURCES:
                raise serializers.ValidationError(
                    {
                        SCORE_SOURCE_FILTER_KEY: "Choose one of: "
                        f"{', '.join(SCORE_SOURCES)}."
                    }
                )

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
        return filters

    def validate(self, data):
        validated_data = super().validate(data)

        # For partial updates, we need to combine the instance data with the incoming data
        if self.instance:
            full_data = self.instance.__dict__.copy()
            full_data.update(validated_data)
            # What was picked belongs to the old type: a request that changes the
            # type names a new evaluation or label, or none for a type without one.
            if full_data["metric_type"] != self.instance.metric_type:
                for field in ("metric", "threshold_metric_value"):
                    if field not in validated_data:
                        full_data[field] = validated_data[field] = None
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
            # The Slack value may come from a duplicate's source row; check what
            # is saved here so a bad one is a 400, not a failed save.
            try:
                validate_slack_webhook_url(full_data.get("slack_webhook_url"))
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    {"slack_webhook_url": exc.messages}
                ) from None

        # A metric type that takes no metric: clear the stored values the request
        # left out. Sent values are still validated below. A feedback score alert
        # keeps its label there, and a topic alert its topic.
        if self.instance and full_data.get("metric_type") not in (
            MonitorMetricTypeChoices.EVALUATION_METRICS.value,
            MonitorMetricTypeChoices.DERIVED_METRIC.value,
            MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
            *TOPIC_METRIC_TYPES,
        ):
            for field in ("metric", "threshold_metric_value"):
                if field not in data:
                    full_data[field] = None
                    validated_data[field] = None

        # Enabling a muted row can reuse a destination saved before validation.
        if self.instance and self.instance.is_mute and data.get("is_mute") is False:
            try:
                validate_slack_webhook_url(full_data.get("slack_webhook_url"))
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    {"slack_webhook_url": exc.messages}
                ) from None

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
        is_feedback = (
            full_data.get("metric_type")
            == MonitorMetricTypeChoices.ANNOTATION_SCORE.value
        )
        # Earlier releases saved feedback score alerts without a label. A change
        # that is not about the rule, such as muting one, still goes through.
        about_the_rule = self.instance is None or bool(
            {"project", "metric_type", "metric", "threshold_metric_value", "filters"}
            & set(data)
        )
        if full_data.get("metric_type") in TOPIC_METRIC_TYPES:
            # Muting, renaming or sending one elsewhere still goes through.
            if self.instance is None or TOPIC_RULE_FIELDS & set(data):
                raise serializers.ValidationError({"metric_type": SET_ON_TOPIC_PAGE})
        elif about_the_rule or not is_feedback:
            if self._validate_metric_type(full_data, choice_from_row=choice_from_row):
                validated_data["threshold_metric_value"] = None
        if is_feedback and about_the_rule:
            self._validate_feedback_filters(filters)
        # A stored non-finite Warning cannot be compared or shown as a number,
        # so an update that leaves it out keeps it instead of failing.
        keeps_non_finite_warning = (
            self.instance is not None
            and "warning_threshold_value" not in data
            and threshold_words(self.instance.warning_threshold_value) is not None
        )
        check_threshold_order = not keeps_non_finite_warning and (
            self.instance is None or bool(_THRESHOLD_ORDER_FIELDS.intersection(data))
        )
        self._validate_threshold_type(full_data, check_order=check_threshold_order)
        if (
            full_data.get("threshold_type")
            == ThresholdCalculationMethodChoices.ANOMALY_DETECTION.value
        ):
            # An anomaly alert has no levels of its own; ones left from a static
            # rule would read as if they still counted.
            validated_data["critical_threshold_value"] = None
            validated_data["warning_threshold_value"] = None
        self._validate_dynatrace(data, full_data)
        if "filters" in validated_data and filters:
            validated_data["filters"] = self.validate_filters(filters)

        self._require_token_for_new_dynatrace_url(validated_data)

        return validated_data

    def _require_token_for_new_dynatrace_url(self, validated_data) -> None:
        """A new Dynatrace URL needs the API token typed again.

        The saved token belongs to the environment it was entered for, so an
        update that moves it to another URL must carry a plain token.
        """
        if self.instance is None or "dynatrace_environment_url" not in validated_data:
            return
        stored = getattr(self.instance, "dynatrace_api_token", None)
        if not stored:
            return

        def norm(url) -> str:
            return (url or "").strip().rstrip("/")

        new_url = norm(validated_data["dynatrace_environment_url"])
        if not new_url or new_url == norm(self.instance.dynatrace_environment_url):
            return
        if not validated_data.get("dynatrace_api_token", stored):
            return  # the token is being cleared
        raw_data = getattr(self, "initial_data", None)
        raw = None
        if isinstance(raw_data, dict):
            raw = raw_data.get("dynatrace_api_token")
        if (
            isinstance(raw, str)
            and raw.strip()
            and raw.strip() != mask_delivery_credential(stored)
        ):
            return  # a token typed for the new URL
        raise serializers.ValidationError(
            {
                "dynatrace_api_token": (
                    "Enter the API token again when you change the Dynatrace "
                    "environment URL."
                )
            }
        )

    def update(self, instance, validated_data):
        # The rule of an anomaly alert changed: what its last check found was
        # about the old one, so it learns again before it alerts.
        if any(
            field in validated_data
            and validated_data[field] != getattr(instance, field)
            for field in ANOMALY_RULE_FIELDS
        ):
            instance.last_evaluation_state = ""
            instance.last_evaluation_at = None
        return super().update(instance, validated_data)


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
        choices=("anomaly_not_supported", "interval_exceeds_window"),
        required=False,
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


# How tracer.utils.monitor names the project: "Metric 'x' for Project 'y'(5.00) ...".
_PROJECT_IN_MESSAGE = re.compile(r"\s+for project '.*'\s*(?=\()", re.I | re.S)


class AgentAlertLogSerializer(serializers.ModelSerializer):
    """A fired alert for an agent: the rule and project it belongs to, and the
    name of the person who resolved it instead of their account."""

    rule_id = serializers.UUIDField(source="alert_id", read_only=True)
    rule_name = serializers.CharField(source="alert.name", read_only=True)
    project_id = serializers.SerializerMethodField()
    project_name = serializers.SerializerMethodField()
    message = serializers.SerializerMethodField()
    link = serializers.SerializerMethodField()
    resolved_by = serializers.CharField(
        source="resolved_by.name", read_only=True, allow_null=True
    )

    class Meta:
        model = UserAlertMonitorLog
        fields = [
            "id",
            "rule_id",
            "rule_name",
            "project_id",
            "project_name",
            "type",
            "message",
            "link",
            "time_window_start",
            "time_window_end",
            "created_at",
            "resolved",
            "resolved_at",
            "resolved_by",
        ]

    def get_project_id(self, log) -> str | None:
        """None for a project of another workspace; the view says which are shown."""
        shown = log.project_is_shown and log.alert.project_id
        return str(log.alert.project_id) if shown else None

    def get_project_name(self, log) -> str | None:
        return log.alert.project.name if self.get_project_id(log) else None

    def get_message(self, log) -> str:
        """The text names the project as well. Without it the metric, its value and the
        threshold stay."""
        if log.alert.project_id is None or log.project_is_shown:
            return str(log.message)
        # The name of the rule comes first, and it may hold the same words.
        start = f"Metric '{log.alert.name}'"
        start = start if log.message.startswith(start) else ""
        text, found = _PROJECT_IN_MESSAGE.subn(" ", log.message[len(start) :])
        return start + text if found else "The alert fired."

    def get_link(self, log) -> str | None:
        is_shown = log.alert.project_id is None or log.project_is_shown
        return log.link if is_shown else None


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


class UserAlertMonitorDuplicateSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(max_length=255)
    # The edited alert to save; masked or blank secrets resolve from the source.
    definition = serializers.DictField(
        child=JsonValueField(allow_null=True),
        required=False,
        help_text=(
            "The copy's settings, as in a create request. A webhook URL, key or "
            "token that is left out, or sent masked, is copied from the original."
        ),
    )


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
    # Feedback score options only: what the alert must pick one of; empty for a
    # label that is measured without a choice.
    choices = serializers.ListField(
        child=serializers.CharField(), read_only=True, required=False
    )


class UserAlertMonitorMetricOptionsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = UserAlertMonitorMetricOptionSerializer(many=True, read_only=True)


class UserAlertMonitorDetailSerializer(serializers.ModelSerializer):
    metric_name = serializers.SerializerMethodField()
    created_by = UserSerializer(read_only=True)
    slack_configured = serializers.SerializerMethodField()
    webhook_configured = serializers.SerializerMethodField()
    pagerduty_configured = serializers.SerializerMethodField()
    dynatrace_configured = serializers.SerializerMethodField()

    def build_standard_field(self, field_name, model_field):
        if field_name in ("slack_webhook_url", "webhook_url"):
            return serializers.URLField, {
                "required": False,
                "allow_blank": True,
                "allow_null": True,
                "max_length": 200,
            }
        if field_name in ("pagerduty_routing_key", "dynatrace_api_token"):
            return serializers.CharField, {
                "required": False,
                "allow_blank": True,
                "allow_null": True,
                "max_length": 255,
            }
        return super().build_standard_field(field_name, model_field)

    class Meta:
        model = UserAlertMonitor
        # fields = "__all__"
        exclude = ["deleted_at", "deleted", "organization", "logs"]

    def get_slack_configured(self, obj) -> bool:
        return bool(getattr(obj, "slack_webhook_url", None))

    def get_webhook_configured(self, obj) -> bool:
        return bool(getattr(obj, "webhook_url", None))

    def get_pagerduty_configured(self, obj) -> bool:
        return bool(getattr(obj, "pagerduty_routing_key", None))

    def get_dynatrace_configured(self, obj) -> bool:
        return bool(getattr(obj, "dynatrace_api_token", None))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        for field_name in (
            "slack_webhook_url",
            "webhook_url",
            "pagerduty_routing_key",
            "dynatrace_api_token",
        ):
            if data.get(field_name):
                data[field_name] = mask_delivery_credential(data[field_name])
        return data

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
            return feedback_metric_name(obj)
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


def threshold_words(value):
    """Return human-readable text for non-finite threshold floats, or None."""
    if value is None or math.isfinite(value):
        return None
    if math.isnan(value):
        return "Not a number"
    return "Infinity" if value > 0 else "-Infinity"

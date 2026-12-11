import uuid

from django.contrib.postgres.fields import ArrayField
from django.core.validators import MinValueValidator
from django.db import models

from accounts.models.organization import Organization
from accounts.models.user import User
from tfc.utils.base_model import BaseModel
from tracer.models.project import Project


class ComparisonOperatorChoices(models.TextChoices):
    """Choices for comparison operators used in threshold conditions."""

    GREATER_THAN = "greater_than", "Greater than"
    LESS_THAN = "less_than", "Less than"
    # GREATER_OR_EQUAL = "greater_or_equal_to", "Greater or equal to"
    # LESS_OR_EQUAL = "less_than_or_equal_to", "Less than or equal to"


class MonitorMetricTypeChoices(models.TextChoices):
    """Choices for different types of metrics that can be monitored."""

    # Error-related metrics
    COUNT_OF_ERRORS = "count_of_errors", "Count of errors"
    ERROR_RATES_FOR_FUNCTION_CALLING = (
        "error_rates_for_function_calling",
        "Error rates for function calling",
    )
    ERROR_FREE_SESSION_RATES = "error_free_session_rates", "Error free session rates"
    # USER_EXPERIENCE_ERROR = "user_experience_error", "User experience error" # TODO: need to add a sep col for this in trace similar to session_id
    SERVICE_PROVIDER_ERROR_RATES = (
        "service_provider_error_rates",
        "Service provider error rates",
    )
    LLM_API_FAILURE_RATES = "llm_api_failure_rates", "LLM API failure rates"

    # Performance metrics
    SPAN_RESPONSE_TIME = "span_response_time", "Span response time"
    LLM_RESPONSE_TIME = "llm_response_time", "LLM response time"

    # Usage and cost metrics
    TOKEN_USAGE = "token_usage", "Token usage"
    DAILY_TOKENS_SPENT = "daily_tokens_spent", "Daily tokens spent"
    MONTHLY_TOKENS_SPENT = "monthly_tokens_spent", "Monthly tokens spent"
    # Sum of span cost in USD over the trailing day.
    DAILY_COST = "daily_cost", "Daily cost (USD)"
    # CREDIT_EXHAUSTION = "credit_exhaustion", "Credit exhaustion" # we don't have this data in the db yet, removed for now

    # Other metrics
    EVALUATION_METRICS = "evaluation_metrics", "Evaluation metrics"
    DERIVED_METRIC = "derived_metric", "Derived metric"
    # Human and end-user scores on one annotation label of the project
    # (``metric`` holds the label id): the share of thumbs-up, the average of a
    # numeric or star label, or the share holding one categorical option.
    ANNOTATION_SCORE = "annotation_score", "Feedback score"
    # RATE_LIMIT_ALERT = "rate_limit_alert", "Rate limit alert" # we don't have this data in the db yet, removed for now


# The ``UserAlertMonitor.filters`` key that narrows a feedback-score monitor to
# one score source (``human``, ``end_user``, ``api``, ...). Absent means every
# source.
SCORE_SOURCE_FILTER_KEY = "score_source"


class ThresholdCalculationMethodChoices(models.TextChoices):
    """Choices for how threshold values are calculated or determined."""

    STATIC = "static", "Static"
    PERCENTAGE_CHANGE = "percentage_change", "Percentage Change"
    ANOMALY_DETECTION = "anomaly_detection", "Anomaly Detection"


class ThresholdRuleChoices(models.TextChoices):
    """How a monitor's saved thresholds are judged.

    EARLIER: saved before the threshold update and not edited since. A
    percentage-change threshold p is a band around the history's mean, mean
    +/- stddev * (1 + p / 100), and a service-provider error rate is the share
    of providers with no errors (tracer.utils.monitor_earlier_rule).
    CURRENT: a percentage-change threshold compares with one previous period,
    baseline * (1 +/- p / 100), and the service-provider error rate is the
    share of providers with errors.
    """

    EARLIER = "earlier", "Earlier"
    CURRENT = "current", "Current"


class UserAlertMonitor(BaseModel):
    """Model for user-defined alert monitors that track various metrics."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)

    # Metric configuration
    metric_type = models.CharField(max_length=100, choices=MonitorMetricTypeChoices)
    metric = models.CharField(
        max_length=2556,
        help_text="Id of the evaluation template.",
        null=True,
        blank=True,
    )

    # Organization and project
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="user_alert_monitors",
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, null=True, blank=True
    )

    # Confidence gating is opt-in and only supported for frozen derived metrics.
    alert_when = models.CharField(
        max_length=16,
        choices=[("point", "Point estimate"), ("confident", "Whole 95% interval")],
        default="point",
        # A build from before this column creates monitors without it.
        db_default="point",
    )

    # Threshold configuration
    threshold_operator = models.CharField(
        max_length=100, choices=ComparisonOperatorChoices
    )
    threshold_type = models.CharField(
        max_length=50,
        choices=ThresholdCalculationMethodChoices,
        default=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE.value,
        help_text="Method to set the threshold for the monitor (Static, Percentage change or Anomaly detection).",
    )
    threshold_metric_value = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="For choice and pass/fail evals, the specific metric value to monitor.",
    )
    critical_threshold_value = models.FloatField(
        validators=[MinValueValidator(0.0)], null=True, blank=True
    )  # will be null for anomaly detection , for percentage change it will be the percentage value, for static it will be the value
    warning_threshold_value = models.FloatField(
        validators=[MinValueValidator(0.0)], null=True, blank=True
    )  # will be null for anomaly detection , for percentage change it will be the percentage value, for static it will be the value

    # Alert frequency and timing
    alert_frequency = models.IntegerField(
        validators=[MinValueValidator(5)],
        default=60,
        help_text="Frequency of alert checks in minutes.",
    )
    auto_threshold_time_window = models.PositiveIntegerField(
        default=60 * 24 * 7,  # 1 week
        help_text="For auto-thresholding. The time window in minutes to calculate the historical mean",
    )
    # Rows saved before this column existed read the database default; a row
    # the server saves now gets the Python default. Set by the server only.
    threshold_rule = models.CharField(
        max_length=16,
        choices=ThresholdRuleChoices,
        default=ThresholdRuleChoices.CURRENT.value,
        db_default=ThresholdRuleChoices.EARLIER.value,
        help_text="How the saved thresholds are judged: earlier for monitors saved before the threshold update and not edited since, current otherwise.",
    )
    # Anomaly detection only: alert when the value is outside mean +/- k * std
    # of the last ``anomaly_history_periods`` evaluation periods.
    # db_default as well: pods from before the migration insert without them.
    anomaly_std_multiplier = models.FloatField(
        default=3.0,
        db_default=3.0,
        help_text="Anomaly detection: how many standard deviations from the mean count as an anomaly.",
    )
    anomaly_history_periods = models.PositiveIntegerField(
        default=7,
        db_default=7,
        help_text="Anomaly detection: how many past evaluation periods form the baseline.",
    )
    last_evaluation_state = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_default="",
        help_text="Anomaly detection: what the last check found (normal, anomaly or insufficient_history); empty before the first check.",
    )
    last_evaluation_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Anomaly detection: when the last check ran.",
    )
    last_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="The last time the monitor was checked for alerts.",
    )

    last_derived_run_id = models.UUIDField(null=True, blank=True, editable=False)

    # Notification settings
    notification_emails: ArrayField = ArrayField(models.EmailField(), default=list)
    slack_webhook_url = models.URLField(null=True, blank=True)
    slack_notes = models.TextField(null=True, blank=True)
    webhook_url = models.URLField(null=True, blank=True)
    pagerduty_routing_key = models.CharField(max_length=255, null=True, blank=True)
    dynatrace_environment_url = models.URLField(null=True, blank=True)
    dynatrace_api_token = models.CharField(max_length=255, null=True, blank=True)

    # Monitor state and configuration
    is_mute = models.BooleanField(default=False)
    filters = models.JSONField(default=dict, blank=True, null=True)
    logs: ArrayField = ArrayField(
        models.JSONField(default=dict), default=list, blank=True, null=True
    )

    def __str__(self):
        return self.name


class AlertTypeChoices(models.TextChoices):
    """Choices for different types of alerts."""

    CRITICAL = "critical", "Critical"
    WARNING = "warning", "Warning"


class UserAlertMonitorLog(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    alert = models.ForeignKey(UserAlertMonitor, on_delete=models.CASCADE)
    type = models.CharField(max_length=100, choices=AlertTypeChoices)
    message = models.TextField()
    resolved = models.BooleanField(default=False)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True
    )
    link = models.URLField(null=True, blank=True)
    time_window_start = models.DateTimeField(null=True, blank=True)
    time_window_end = models.DateTimeField(null=True, blank=True)

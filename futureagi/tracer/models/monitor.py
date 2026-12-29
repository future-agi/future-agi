import os
import uuid

import structlog
from cryptography.fernet import InvalidToken, MultiFernet
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.validators import MinValueValidator, URLValidator
from django.db import models, router, transaction

from accounts.models.organization import Organization
from accounts.models.user import User
from integrations.services.credentials import (
    EncryptionKeyNotConfigured,
    _build_fernet_list,
    _is_explicit_local_or_test,
    _parse_key_entries,
    _read_optional_setting_or_env,
)
from tfc.utils.base_model import BaseModel
from tracer.models.project import Project
from tracer.validators import validate_slack_webhook_url

logger = structlog.get_logger(__name__)

ENCRYPTED_DELIVERY_PREFIX = "enc:v1:"


def _delivery_fernet() -> MultiFernet | None:
    """Resolve delivery webhook Fernets following CredentialManager key precedence."""
    multi_keys = _parse_key_entries(
        _read_optional_setting_or_env("INTEGRATION_ENCRYPTION_KEYS")
    )
    prev_keys = _parse_key_entries(
        _read_optional_setting_or_env("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS")
    )
    if multi_keys:
        primary_keys = multi_keys
        from_single_setting = False
    else:
        primary_keys = _parse_key_entries(
            getattr(settings, "INTEGRATION_ENCRYPTION_KEY", "")
        )
        from_single_setting = True

    if (
        from_single_setting
        and getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", False)
        and not getattr(settings, "TESTING", False)
        and not _is_explicit_local_or_test()
    ):
        raise EncryptionKeyNotConfigured(
            "Refusing to encrypt delivery credentials with an ephemeral "
            "INTEGRATION_ENCRYPTION_KEY outside explicit local/test mode."
        )

    ordered: list[bytes] = []
    seen: set[bytes] = set()
    for key_bytes in (*primary_keys, *prev_keys):
        if key_bytes not in seen:
            seen.add(key_bytes)
            ordered.append(key_bytes)
    if not ordered:
        return None
    result = _build_fernet_list(ordered)
    if isinstance(result, int):
        raise EncryptionKeyNotConfigured(
            "INTEGRATION_ENCRYPTION_KEY is not a valid Fernet key "
            "(32 url-safe base64-encoded bytes)."
        ) from None
    return MultiFernet(result)


def encrypt_delivery_value(value: str) -> str:
    if not value or value.startswith(ENCRYPTED_DELIVERY_PREFIX):
        return value
    if _is_ephemeral_delivery_key():
        return value
    fernet = _delivery_fernet()
    if fernet is None:
        return value
    token = fernet.encrypt(value.encode("utf-8")).decode("utf-8")
    return f"{ENCRYPTED_DELIVERY_PREFIX}{token}"


def encrypt_delivery_credential(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    return encrypt_delivery_value(value)


def decrypt_delivery_credential(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    return decrypt_delivery_value(value)


MONITOR_DELIVERY_CREDENTIAL_FIELDS = (
    "slack_webhook_url",
    "webhook_url",
    "pagerduty_routing_key",
    "dynatrace_api_token",
)


def mask_delivery_credential(value: str | None) -> str | None:
    """Mask a delivery webhook URL or API token for safe API responses."""
    from urllib.parse import urlparse

    if value is None or value == "":
        return value
    plain = decrypt_delivery_value(value) or ""
    if not plain:
        return plain
    parsed = urlparse(plain)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        tail = plain[-4:] if len(plain) >= 4 else plain
        return f"{parsed.scheme}://{parsed.netloc}/****{tail}"
    return f"****{plain[-4:]}" if len(plain) >= 8 else "****"


def _is_ephemeral_delivery_key() -> bool:
    explicit = getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", None)
    if explicit is not None:
        return bool(explicit)
    if getattr(settings, "TESTING", False):
        return False
    env_type = (
        str(getattr(settings, "ENV_TYPE", os.environ.get("ENV_TYPE", "local")))
        .strip()
        .lower()
    )
    has_persistent_key = bool(
        os.environ.get("INTEGRATION_ENCRYPTION_KEY", "").strip()
        or _read_optional_setting_or_env("INTEGRATION_ENCRYPTION_KEYS")
    )
    return env_type == "local" and not has_persistent_key


def backfill_encrypted_monitor_webhooks(
    using: str | None = None,
    *,
    batch_size: int = 500,
) -> int:
    """Idempotently encrypt plaintext monitor delivery credentials in bounded batches.

    Covers Slack webhook URLs, generic webhook URLs, PagerDuty routing keys,
    and Dynatrace API tokens. Filters plaintext candidates directly in SQL,
    locks each batch with ``FOR UPDATE`` (``SKIP LOCKED`` when supported),
    preserves existing ``enc:v1:`` ciphertext byte-for-byte, and skips empty
    or NULL columns. Never encrypts with an ephemeral per-process local key
    so unconfigured local installations remain readable across restarts.
    """
    from django.db import DEFAULT_DB_ALIAS, connections, transaction
    from psycopg import sql

    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if _is_ephemeral_delivery_key() or _delivery_fernet() is None:
        return 0

    db_alias = using or DEFAULT_DB_ALIAS
    conn = connections[db_alias]
    table_name = UserAlertMonitor._meta.db_table
    if table_name not in conn.introspection.table_names():
        return 0

    with conn.cursor() as cursor:
        existing_cols = {
            col.name
            for col in conn.introspection.get_table_description(cursor, table_name)
        }
    columns = tuple(
        col for col in MONITOR_DELIVERY_CREDENTIAL_FIELDS if col in existing_cols
    )
    if not columns:
        return 0

    tbl_ident = sql.Identifier(table_name)
    pk_ident = sql.Identifier(UserAlertMonitor._meta.pk.column)
    col_idents = sql.SQL(", ").join(sql.Identifier(c) for c in columns)
    prefix_like = f"{ENCRYPTED_DELIVERY_PREFIX}%"
    plaintext_pred = sql.SQL(" OR ").join(
        sql.SQL("({col} IS NOT NULL AND {col} <> '' AND {col} NOT LIKE %s)").format(
            col=sql.Identifier(c)
        )
        for c in columns
    )
    lock_sql = sql.SQL("")
    if conn.features.has_select_for_update:
        lock_sql = (
            sql.SQL(" FOR UPDATE SKIP LOCKED")
            if conn.features.has_select_for_update_skip_locked
            else sql.SQL(" FOR UPDATE")
        )

    from accounts.services.hard_erase_sql import sql_authority

    updated = 0
    last_id: uuid.UUID | None = None
    while True:
        with transaction.atomic(using=db_alias), sql_authority(db_alias, "seal"):
            where_sql = sql.SQL("({pred})").format(pred=plaintext_pred)
            params: list[str | uuid.UUID | int] = [prefix_like] * len(columns)
            if last_id is not None:
                where_sql = sql.SQL("{pk} > %s AND ({pred})").format(
                    pk=pk_ident, pred=plaintext_pred
                )
                params = [last_id, *params]
            params.append(batch_size)
            with conn.cursor() as cursor:
                cursor.execute(
                    sql.SQL(
                        "SELECT {pk}, {cols} FROM {tbl} "
                        "WHERE {where} ORDER BY {pk} LIMIT %s{lock}"
                    ).format(
                        pk=pk_ident,
                        cols=col_idents,
                        tbl=tbl_ident,
                        where=where_sql,
                        lock=lock_sql,
                    ),
                    params,
                )
                rows = cursor.fetchall()
            if not rows:
                break
            with conn.cursor() as cursor:
                for row in rows:
                    pk = row[0]
                    last_id = pk
                    assignments: list[sql.Composable] = []
                    update_params: list[str | uuid.UUID] = []
                    for col_name, raw_value in zip(columns, row[1:], strict=True):
                        if raw_value and not str(raw_value).startswith(
                            ENCRYPTED_DELIVERY_PREFIX
                        ):
                            encrypted = encrypt_delivery_value(str(raw_value))
                            if encrypted != raw_value:
                                assignments.append(
                                    sql.SQL("{col} = %s").format(
                                        col=sql.Identifier(col_name)
                                    )
                                )
                                update_params.append(encrypted)
                    if assignments:
                        update_params.append(pk)
                        cursor.execute(
                            sql.SQL("UPDATE {tbl} SET {sets} WHERE {pk} = %s").format(
                                tbl=tbl_ident,
                                sets=sql.SQL(", ").join(assignments),
                                pk=pk_ident,
                            ),
                            update_params,
                        )
                        updated += 1
        if len(rows) < batch_size:
            break

    return updated


def decrypt_delivery_value(value: str) -> str:
    if not value or not value.startswith(ENCRYPTED_DELIVERY_PREFIX):
        return value
    fernet = _delivery_fernet()
    if fernet is None:
        return value
    token = value[len(ENCRYPTED_DELIVERY_PREFIX) :]
    try:
        return fernet.decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        logger.warning("encrypted_delivery_field_decrypt_failed")
        return value


class EncryptedDeliverySecretField(models.TextField):
    """Stores opaque monitor delivery secrets encrypted at rest with ``enc:v1:`` Fernet ciphertext.

    Every ORM write (``save``, ``create``, ``QuerySet.update``, ``bulk_create``,
    ``bulk_update``) encrypts plaintext values, while query lookups remain
    plaintext so prefix and empty/null filters work as expected.
    """

    def get_db_prep_value(self, value, connection, prepared=False):
        prepared_value = super().get_db_prep_value(value, connection, prepared)
        if prepared_value is None or prepared_value == "":
            return prepared_value
        if not prepared:
            return encrypt_delivery_value(str(prepared_value))
        return prepared_value

    def from_db_value(self, value, expression, connection):
        if value is None or value == "":
            return value
        return decrypt_delivery_value(str(value))

    def to_python(self, value):
        if value is None or value == "":
            return value
        return decrypt_delivery_value(str(value))


class EncryptedDeliveryField(EncryptedDeliverySecretField):
    """Stores monitor webhook URLs encrypted at rest with ``enc:v1:`` Fernet ciphertext."""

    default_validators = [URLValidator()]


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

    # Topics: set on a topic page in Insights › Topics, evaluated from the
    # Topics store (tracer.services.topics.alerts), never from ClickHouse.
    TOPIC_MEASURE = "topic_measure", "Topic measure"
    TOPIC_VOLUME = "topic_volume", "Topic volume"
    TOPIC_NEW = "topic_new", "New topic"


# Saved by older clients but not computed yet: new alerts of these types
# are refused and existing ones report a configuration error.
UNSUPPORTED_ALERT_METRIC_TYPES = frozenset(
    {MonitorMetricTypeChoices.ANNOTATION_SCORE.value}
)
UNSUPPORTED_ALERT_METRIC_TYPE_MESSAGE = "Feedback score alerts are not supported yet."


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
    """How a monitor's saved thresholds are judged."""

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
    threshold_rule = models.CharField(
        max_length=16,
        choices=ThresholdRuleChoices,
        default=ThresholdRuleChoices.CURRENT.value,
        db_default=ThresholdRuleChoices.EARLIER.value,
        help_text="How the saved thresholds are judged: earlier for monitors saved before the threshold update and not edited since, current otherwise.",
    )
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
    slack_webhook_url = EncryptedDeliveryField(null=True, blank=True)
    slack_notes = models.TextField(null=True, blank=True)
    webhook_url = EncryptedDeliveryField(null=True, blank=True)
    pagerduty_routing_key = EncryptedDeliverySecretField(null=True, blank=True)
    dynatrace_environment_url = models.URLField(null=True, blank=True)
    dynatrace_api_token = EncryptedDeliverySecretField(null=True, blank=True)

    # Monitor state and configuration
    is_mute = models.BooleanField(default=False)
    filters = models.JSONField(default=dict, blank=True, null=True)
    logs: ArrayField = ArrayField(
        models.JSONField(default=dict), default=list, blank=True, null=True
    )

    @staticmethod
    def _is_encrypted_ciphertext(value) -> bool:
        return isinstance(value, str) and value.startswith(ENCRYPTED_DELIVERY_PREFIX)

    def clean(self):
        super().clean()
        if not self._is_encrypted_ciphertext(self.slack_webhook_url):
            validate_slack_webhook_url(self.slack_webhook_url)

    def save(
        self, force_insert=False, force_update=False, using=None, update_fields=None
    ):
        using = using or router.db_for_write(type(self), instance=self)
        if update_fields is not None:
            update_fields = frozenset(update_fields)
        kwargs = {
            "force_insert": force_insert,
            "force_update": force_update,
            "using": using,
            "update_fields": update_fields,
        }
        fields = {"slack_webhook_url", "is_mute", "deleted"}
        written = fields if update_fields is None else fields & update_fields
        if not written:
            return super().save(**kwargs)
        if self._state.adding:
            if not self._is_encrypted_ciphertext(self.slack_webhook_url):
                validate_slack_webhook_url(self.slack_webhook_url)
            return super().save(**kwargs)

        # Old destinations may remain on a rename, mute or soft delete. Check
        # only a changed destination or a transition back to active delivery.
        with transaction.atomic(using=using):
            previous = (
                type(self)
                .all_objects.using(using)
                .select_for_update(of=("self",))
                .filter(pk=self.pk)
                .only("slack_webhook_url", "is_mute", "deleted")
                .first()
            )
            if previous is None:
                if not self._is_encrypted_ciphertext(self.slack_webhook_url):
                    validate_slack_webhook_url(self.slack_webhook_url)
            else:
                # Deferred fields and attributes omitted from a partial save
                # keep the database value, not an unsaved value on the instance.
                current = {field: getattr(previous, field) for field in fields}
                for field in written.intersection(self.__dict__):
                    current[field] = self.__dict__[field]
                reactivating = (
                    (previous.is_mute or previous.deleted)
                    and not current["is_mute"]
                    and not current["deleted"]
                )
                url = current["slack_webhook_url"]
                if reactivating or url != previous.slack_webhook_url:
                    # Undecryptable enc:v1: ciphertext kept from a retired/missing
                    # key cannot be plaintext-validated without the retired key.
                    if not (
                        self._is_encrypted_ciphertext(url)
                        and url == previous.slack_webhook_url
                    ):
                        validate_slack_webhook_url(url)
            return super().save(**kwargs)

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

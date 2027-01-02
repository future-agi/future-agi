import logging
import re
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import transaction
from rest_framework import serializers

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.serializers.notification_filters import NotificationFiltersSerializer
from agentcc.services.alert_dispatcher import (
    BUDGET_EVENTS,
    threshold_errors,
    wanted_pending,
)
from agentcc.services.email_sender import VERIFY_CERTIFICATE
from agentcc.services.notification_filters import FilterError, normalize_filters
from agentcc.services.url_safety import (
    SMTP_PRIVATE_HOST_ERROR,
    ensure_public_smtp_host_port,
)
from integrations.services.credentials import CredentialManager

logger = logging.getLogger(__name__)

VALID_EVENTS = [e[0] for e in AgentccEmailAlert.EVENT_CHOICES]
VALID_PROVIDERS = [p[0] for p in AgentccEmailAlert.PROVIDER_CHOICES]
CREDENTIAL_KEYS = ("api_key", "password")
MASKED_CREDENTIAL = "****"
SENSITIVE_CONFIG_KEYS = frozenset({"api_key", "password"})
SMTP_PASSWORD_REQUIRED = (
    "Enter the SMTP password again: the saved one is only sent to the host "
    "and port it was saved for."
)
# "Name <address>"; a name with a comma or an @ in it must be quoted.
_NAMED_ADDRESS = re.compile(r'(?:"[^"<>\r\n]*"[ \t]*|[^"<>,@\r\n]*)<([^<>\s]+)>')

SMTP_SERVER_MOVED = (
    "Somebody changed the mail server of this alert meanwhile. Open it again and enter "
    "the password for the server it shows."
)
PROVIDER_MOVED = (
    "Somebody changed the email provider of this alert meanwhile. Open it again and "
    "enter the API key for the provider it shows."
)
# "Name <address>"; a name with a comma or an @ in it must be quoted.
_NAMED_ADDRESS = re.compile(r'(?:"[^"<>\r\n]*"[ \t]*|[^"<>,@\r\n]*)<([^<>\s]+)>')


class AgentccEmailAlertSerializer(serializers.ModelSerializer):
    provider_config = serializers.SerializerMethodField()
    # Whether a Temporal worker is sending event emails, set by the list view
    # (None elsewhere): with none, events are not emailed.
    delivery_worker_available = serializers.SerializerMethodField()
    # The last email went to a mail server whose certificate could not be verified.
    certificate_unverified = serializers.SerializerMethodField()
    # The mail server or the provider has the last email and did not confirm it in time.
    delivery_unconfirmed = serializers.SerializerMethodField()
    filters = NotificationFiltersSerializer(read_only=True)

    class Meta:
        model = AgentccEmailAlert
        fields = [
            "id",
            "organization",
            "name",
            "recipients",
            "events",
            "thresholds",
            "provider",
            "provider_config",
            "is_active",
            "cooldown_minutes",
            "filters",
            "last_triggered_at",
            "last_error",
            "last_error_at",
            "delivery_worker_available",
            "certificate_unverified",
            "delivery_unconfirmed",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "last_triggered_at",
            "last_error",
            "last_error_at",
            "created_at",
            "updated_at",
        ]

    def get_delivery_worker_available(self, obj):
        return self.context.get("delivery_worker_available")

    def get_certificate_unverified(self, obj):
        return bool((obj.dispatch_state or {}).get("certificate_unverified"))

    def get_delivery_unconfirmed(self, obj):
        return bool((obj.dispatch_state or {}).get("unconfirmed"))

    def get_provider_config(self, obj):
        """Return masked config (hide sensitive values)."""
        if not obj.encrypted_config:
            return {}
        try:
            config = CredentialManager.decrypt(bytes(obj.encrypted_config))
            masked = {}
            for key, value in config.items():
                if (
                    isinstance(key, str)
                    and key.lower() in SENSITIVE_CONFIG_KEYS
                    and value
                ):
                    masked[key] = MASKED_CREDENTIAL
                elif key != VERIFY_CERTIFICATE:  # not a setting that a caller has
                    masked[key] = value
            return masked
        except Exception:
            logger.exception(
                "Failed to decrypt email alert config for alert %s", obj.id
            )
            return {}


def _is_email(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        validate_email(value)
    except DjangoValidationError:
        return False
    return True


def _is_mailbox(value) -> bool:
    """An email address, plain or as 'Name <address>'. Resend and SMTP take
    both; SendGrid takes only the plain address."""
    if not isinstance(value, str):
        return False
    named = _NAMED_ADDRESS.fullmatch(value)
    return _is_email(named.group(1) if named else value)


def _has_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _keeps_username_alone(config: dict, saved: dict) -> bool:
    """An alert of an earlier version can hold a user name without a password. It
    sends without a login, and a save that leaves both as they are goes through."""
    return (
        _has_text(saved.get("username"))
        and not _has_text(saved.get("password"))
        and config.get("username") == saved["username"]
        and not _has_text(config.get("password"))
    )


def _provider_config_errors(provider: str, config: dict, saved: dict) -> list[str]:
    """What is wrong with the mail settings. ``saved``: those that the alert has now
    for this provider, {} without."""
    errors = []
    if provider in ("sendgrid", "resend"):
        if not _has_text(config.get("api_key")):
            errors.append("API key is required.")
    if provider == "smtp":
        if not _has_text(config.get("host")):
            errors.append("SMTP host is required.")
        if _has_text(config.get("username")) != _has_text(
            config.get("password")
        ) and not _keeps_username_alone(config, saved):
            errors.append("Enter both an SMTP username and password, or neither.")
    sender = config.get("from_email")
    if provider == "sendgrid":
        valid_sender = _is_email(sender)
    else:
        # The sender that the alert has can be a host name without a dot.
        kept = _has_text(sender) and sender == saved.get("from_email")
        valid_sender = kept or _is_mailbox(sender)
    if not valid_sender:
        errors.append("From email must be a valid email address.")
    return errors


class ShownConnectionSerializer(serializers.Serializer):
    """Where the emails of an alert went when its form was opened."""

    provider = serializers.CharField()
    host = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    port = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class AgentccEmailAlertWriteSerializer(serializers.ModelSerializer):
    provider_config = serializers.JSONField(required=False, default=dict)
    shown_connection = ShownConnectionSerializer(
        required=False,
        write_only=True,
        help_text=(
            "The saved provider, host and port that a password or an API key in this "
            "request was typed for. Nothing is saved when they are others by now."
        ),
    )
    filters = NotificationFiltersSerializer(required=False)
    cooldown_minutes = serializers.IntegerField(min_value=0, required=False)

    class Meta:
        model = AgentccEmailAlert
        fields = [
            "name",
            "recipients",
            "events",
            "thresholds",
            "provider",
            "provider_config",
            "shown_connection",
            "is_active",
            "cooldown_minutes",
            "filters",
        ]

    def validate_filters(self, value):
        try:
            return normalize_filters(value)
        except FilterError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_name(self, value):
        organization = (
            self.instance.organization
            if isinstance(self.instance, AgentccEmailAlert)
            else self.context.get("organization")
        )
        if organization is None:
            return value
        taken = AgentccEmailAlert.no_workspace_objects.filter(
            organization=organization, name=value, deleted=False
        )
        if isinstance(self.instance, AgentccEmailAlert):
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError(
                "An email alert with this name already exists."
            )
        return value

    def validate_recipients(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("recipients must be a JSON array")
        # An entry that the alert has stays valid. validate() refuses another one with
        # the 'Name <address>' form for SendGrid.
        saved = (
            self.instance.recipients or []
            if isinstance(self.instance, AgentccEmailAlert)
            else []
        )
        for email in value:
            if email not in saved and not _is_mailbox(email):
                raise serializers.ValidationError(f"Invalid email: {email}")
        return value

    def validate_thresholds(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("thresholds must be a JSON object")
        errors = threshold_errors(value)
        if errors:
            raise serializers.ValidationError(errors)
        return value

    def validate_events(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("events must be a JSON array")
        for event in value:
            if event not in VALID_EVENTS:
                raise serializers.ValidationError(
                    f"Invalid event '{event}'. Valid: {', '.join(VALID_EVENTS)}"
                )
        return value

    def validate_provider(self, value):
        if value not in VALID_PROVIDERS:
            raise serializers.ValidationError(
                f"Invalid provider '{value}'. Valid: {', '.join(VALID_PROVIDERS)}"
            )
        return value

    def validate_provider_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("provider_config must be a JSON object")
        for key in CREDENTIAL_KEYS:
            if key in value and not isinstance(value[key], str):
                raise serializers.ValidationError(f"{key} must be a string")
        # The stars that a read shows in the place of a saved secret are no new one.
        return {
            key: item
            for key, item in value.items()
            if not (key in CREDENTIAL_KEYS and item == MASKED_CREDENTIAL)
        }

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = (
            self.instance if isinstance(self.instance, AgentccEmailAlert) else None
        )
        if instance is not None and attrs == {"is_active": False}:
            return attrs

        provider = attrs.get(
            "provider", instance.provider if instance is not None else "sendgrid"
        )
        if instance is not None:
            _refuse_moved(instance, attrs)
        # What a save leaves as it is, is checked only when it switches the alert on.
        checks_all = instance is None or (
            attrs.get("is_active") is True and not instance.is_active
        )
        config_changed = (
            instance is None or "provider" in attrs or "provider_config" in attrs
        )
        errors: dict[str, Any] = {}
        recipients = attrs.get(
            "recipients", instance.recipients if instance is not None else []
        )
        if not recipients:
            if checks_all or "recipients" in attrs:
                errors["recipients"] = "Add at least one recipient."
        elif provider == "sendgrid" and ("recipients" in attrs or "provider" in attrs):
            saved: list = []
            if instance is not None and instance.provider == provider:
                saved = instance.recipients or []
            named = [e for e in recipients if e not in saved and not _is_email(e)]
            if named:
                errors["recipients"] = f"Invalid email: {named[0]}"
        events = attrs.get("events", instance.events if instance is not None else [])
        if not events and (checks_all or "events" in attrs):
            errors["events"] = "Select at least one event."
        config: dict[str, Any] = {}
        if checks_all or config_changed:
            config = self._config_after_save(instance, provider, attrs)
            config_errors = _provider_config_errors(
                provider, config, _saved_config_for(instance, provider)
            )
            if config_errors:
                errors["provider_config"] = config_errors
        if errors:
            raise serializers.ValidationError(errors)

        if provider == "smtp" and config_changed:
            try:
                ensure_public_smtp_host_port(
                    config.get("host"),
                    config.get("port", 587),
                    SMTP_PRIVATE_HOST_ERROR,
                )
            except ValueError as exc:
                raise serializers.ValidationError(
                    {"provider_config": str(exc)}
                ) from None
        return attrs

    def _config_after_save(self, instance, provider, attrs):
        incoming = attrs.get("provider_config") or {}
        current = _saved_config_for(instance, provider)
        if provider == "smtp":
            username = incoming.get("username", current.get("username"))
            if username and not incoming.get("password"):
                # A user name with an empty password: the saved one stays.
                incoming = {k: v for k, v in incoming.items() if k != "password"}
            merged = _merge_smtp_provider_config(current, incoming)
            if (
                current.get("password")
                and merged.get("password")
                and "password" not in incoming
                and _smtp_server(merged) != _smtp_server(current)
            ):
                raise serializers.ValidationError(
                    {"provider_config": SMTP_PASSWORD_REQUIRED}
                )
            return merged
        return {**current, **incoming}

    def create(self, validated_data):
        provider_config = validated_data.pop("provider_config", {})
        validated_data.pop("shown_connection", None)
        if validated_data.get("provider") == "smtp" and provider_config:
            provider_config = _merge_smtp_provider_config({}, provider_config)
        instance = AgentccEmailAlert.no_workspace_objects.create(**validated_data)
        if provider_config:
            instance.encrypted_config = CredentialManager.encrypt(provider_config)
            instance.save(update_fields=["encrypted_config"])
        return instance

    def update(self, instance, validated_data):
        """Change the alert as it is now, not as it was read before the host name was
        looked up: meanwhile events can come, an email can go out, and somebody else can
        save. Only the fields of this save and the state they touch are written."""
        with transaction.atomic():
            current = (
                AgentccEmailAlert.no_workspace_objects.select_for_update()
                .filter(pk=instance.pk)
                .first()
            )
            if current is None:
                raise serializers.ValidationError("Email alert not found.")
            return self._update_locked(current, validated_data)

    def _update_locked(self, alert, validated_data):
        _refuse_moved(alert, validated_data)
        attrs = dict(validated_data)
        attrs.pop("shown_connection", None)
        config_sent = attrs.pop("provider_config", None) is not None
        provider = attrs.get("provider", alert.provider)
        provider_changed = provider != alert.provider
        written = {*attrs, "dispatch_state", "updated_at"}
        state = dict(alert.dispatch_state or {})
        if provider_changed or config_sent:
            # Corrected mail settings are tried at once, not after the wait
            # that the failed sends built up (services/alert_dispatcher.py).
            state["retry"] = {}
            before = _saved_config(alert)
            config = self._config_after_save(alert, provider, validated_data)
            errors = _provider_config_errors(
                provider, config, {} if provider_changed else before
            )
            if errors:
                raise serializers.ValidationError({"provider_config": errors})
            if config.get(VERIFY_CERTIFICATE) is True:
                state["certificate_unverified"] = False
            elif _uses_tls(config) != _uses_tls(before):
                state["certificate_unverified"] = None  # nobody looked yet
            alert.encrypted_config = CredentialManager.encrypt(config)
            written.add("encrypted_config")
        if provider_changed:
            state |= {"certificate_unverified": False, "unconfirmed": False}
        for attr, value in attrs.items():
            setattr(alert, attr, value)
        state["pending"] = wanted_pending(alert, state.get("pending"))
        wanted_budgets = set(wanted_pending(alert, dict.fromkeys(BUDGET_EVENTS, True)))
        if not wanted_budgets:
            state["sending"] = {}  # not told, and not to wait either
        elif isinstance(state.get("sending"), dict):
            state["sending"] = {
                k: v
                for k, v in state["sending"].items()
                if (
                    v.get("event", "budget.exceeded")
                    if isinstance(v, dict)
                    else "budget.exceeded"
                )
                in wanted_budgets
            }
        alert.dispatch_state = state
        alert.save(update_fields=written)
        return alert


def _saved_config(alert) -> dict:
    if not alert.encrypted_config:
        return {}
    return CredentialManager.decrypt(bytes(alert.encrypted_config))


def _saved_config_for(alert, provider) -> dict:
    """The mail settings that the alert has for ``provider``, {} without."""
    if alert is None or alert.provider != provider:
        return {}
    return _saved_config(alert)


def _refuse_moved(alert, attrs):
    """Refuse a password or a key that was typed for another server than the alert has by
    now: joined to that one, it would go to somebody that its owner did not see."""
    shown = attrs.get("shown_connection")
    typed = attrs.get("provider_config") or {}
    if not shown or not any(typed.get(key) for key in CREDENTIAL_KEYS):
        return
    moved = shown["provider"] != alert.provider or (
        alert.provider == "smtp"
        and _smtp_server(shown) != _smtp_server(_saved_config(alert))
    )
    if moved:
        raise serializers.ValidationError(
            {
                "provider_config": PROVIDER_MOVED
                if typed.get("api_key")
                else SMTP_SERVER_MOVED
            }
        )


def _normalize_smtp_host(host) -> str:
    return host.strip().lower() if isinstance(host, str) else ""


def _smtp_server(config: dict) -> tuple[str, str]:
    # A saved port may be null or text; the sender reads null as 587.
    port = config.get("port")
    port = "587" if port is None else str(port).strip()
    return _normalize_smtp_host(config.get("host")), port


def _merge_smtp_provider_config(current_config: dict, incoming_config: dict) -> dict:
    """Merge SMTP provider_config updates with secure TLS reset on relay host change.

    ``use_tls: null`` is treated as unset (never as an explicit False override).
    When the relay ``host`` changes, ``use_tls`` resets to ``True`` unless the
    caller explicitly changes it to a different boolean than the previous relay's
    setting (so a UI dialog resending an unchanged ``use_tls: false`` still
    resets to ``True`` on host change).
    """
    merged = {**current_config, **incoming_config}
    old_host = _normalize_smtp_host(current_config.get("host"))
    new_host = _normalize_smtp_host(merged.get("host"))
    host_changed = bool(old_host and new_host and old_host != new_host)

    current_tls_bool = _uses_tls(current_config)
    has_incoming_tls = "use_tls" in incoming_config
    incoming_tls = incoming_config.get("use_tls")

    if host_changed:
        if isinstance(incoming_tls, bool) and incoming_tls != current_tls_bool:
            merged["use_tls"] = incoming_tls
        else:
            merged["use_tls"] = True
    elif has_incoming_tls and incoming_tls is None:
        merged["use_tls"] = current_tls_bool
    elif "use_tls" not in merged or merged["use_tls"] is None:
        merged["use_tls"] = True

    if not (merged.get("username") or incoming_config.get("password")):
        if not current_config.get("username"):
            # An alert of an earlier version can hold a password without a user name. It
            # sends without a login, and the password alone stops no save.
            merged.pop("password", None)

    # Whatever the caller sent. A page sends the mail settings with every save, so only a
    # changed connection starts the check of an alert from before there was one.
    merged[VERIFY_CERTIFICATE] = (
        current_config.get(VERIFY_CERTIFICATE) is True
        or _smtp_server(merged) != _smtp_server(current_config)
        or _smtp_login(merged) != _smtp_login(current_config)
        or (
            _uses_tls(merged) != current_tls_bool
            # Pages of earlier versions send use_tls true with the host in every save,
            # and have no field for it: nobody chose it then.
            and "host" not in incoming_config
        )
    )
    return merged


def _uses_tls(config: dict) -> bool:
    use_tls = config.get("use_tls")
    return use_tls if isinstance(use_tls, bool) else True


def _smtp_login(config: dict) -> tuple:
    """What the sender signs in with: nothing unless both are there."""
    login = (config.get("username"), config.get("password"))
    return login if all(login) else ()


class AgentccEmailAlertTestSerializer(serializers.Serializer):
    recipient_override = serializers.EmailField(required=False)

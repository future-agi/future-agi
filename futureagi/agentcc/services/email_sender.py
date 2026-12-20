import logging
import re
import smtplib
import ssl
from datetime import UTC, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

from agentcc.services.url_safety import (
    SMTP_PRIVATE_HOST_ERROR,
    resolve_public_smtp_target,
)
from integrations.services.credentials import CredentialManager
from tfc.temporal.drop_in import temporal_activity

logger = logging.getLogger(__name__)
EMAIL_DELIVERY_ERROR = "Failed to send alert email."

# The Temporal task queue event alert emails are sent from. A worker must poll
# it, or queued sends never run.
ALERT_EMAIL_QUEUE = "default"
WORKER_STATUS_CACHE_KEY = "agentcc:email-alert-worker-available"
WORKER_STATUS_CACHE_SECONDS = 30
WORKER_STATUS_TIMEOUT_SECONDS = 3
MAX_DELIVERY_ERROR_LENGTH = 500

# A provider's HTTP error ends with its response body, which is not ours to
# store; the status alone says what went wrong.
_PROVIDER_HTTP_ERROR = re.compile(r"^(SendGrid|Resend) error \(HTTP \d+\)")


def safe_delivery_error(error):
    """The part of a send error that is safe to keep on the alert and show.

    send_alert_email's errors are fixed messages, except the provider HTTP
    errors, whose response body is dropped. No error carries credentials.
    """
    text = str(error or EMAIL_DELIVERY_ERROR)
    match = _PROVIDER_HTTP_ERROR.match(text)
    if match:
        return f"{match.group(0)}."
    return text[:MAX_DELIVERY_ERROR_LENGTH]


def dispatch_error_message(exc):
    """Why an event email could not be queued, without the exception's text."""
    return (
        f"The email could not be queued ({type(exc).__name__}). Email alerts "
        f"need a Temporal server and a worker on the '{ALERT_EMAIL_QUEUE}' queue."
    )


def record_delivery_error(alert_id, message):
    from agentcc.models import AgentccEmailAlert

    AgentccEmailAlert.no_workspace_objects.filter(id=alert_id).update(
        last_error=message, last_error_at=datetime.now(UTC)
    )


def clear_delivery_error(alert_id):
    from agentcc.models import AgentccEmailAlert

    AgentccEmailAlert.no_workspace_objects.filter(
        id=alert_id, last_error__isnull=False
    ).update(last_error=None, last_error_at=None)


def alert_email_worker_available():
    """True if a Temporal worker polled the alert email queue recently.

    False when none did or Temporal cannot be reached: either way a queued
    event email is not sent. Cached briefly, so listing alerts does not ask
    Temporal every time.
    """
    from django.core.cache import cache

    cached = cache.get(WORKER_STATUS_CACHE_KEY)
    if cached is not None:
        return cached

    try:
        from tfc.temporal.common.client import _run_async_in_sync_context, get_client
        from tfc.temporal.health import a_queue_has_live_poller

        async def _check():
            client = await get_client()
            return await a_queue_has_live_poller(
                client, ALERT_EMAIL_QUEUE, datetime.now(UTC)
            )

        available = bool(
            _run_async_in_sync_context(_check, timeout=WORKER_STATUS_TIMEOUT_SECONDS)
        )
    except Exception as exc:  # noqa: BLE001 - unreachable Temporal means no worker
        logger.warning(
            "Could not check the email alert worker (%s)", type(exc).__name__
        )
        available = False
    cache.set(WORKER_STATUS_CACHE_KEY, available, WORKER_STATUS_CACHE_SECONDS)
    return available


def send_alert_email(
    alert, event_type, context=None, recipient_override=None, check_cooldown=True
):
    """Send an alert email using the configured provider.

    Args:
        alert: AgentccEmailAlert instance.
        event_type: The event type string that triggered this alert.
        context: Optional dict with event-specific details.
        recipient_override: Optional single email address for test sends.
        check_cooldown: False when the caller has already started the cooldown.

    Returns:
        dict with success status and any error message.
    """
    recipients = [recipient_override] if recipient_override else alert.recipients
    if not recipients:
        return {"success": False, "error": "No recipients configured."}

    # Decrypt provider config
    config = {}
    if alert.encrypted_config:
        try:
            config = CredentialManager.decrypt(bytes(alert.encrypted_config))
        except Exception:
            return {"success": False, "error": "Invalid provider configuration."}

    # Check cooldown
    if check_cooldown and not recipient_override and alert.last_triggered_at:
        elapsed = (datetime.now(UTC) - alert.last_triggered_at).total_seconds()
        if elapsed < alert.cooldown_minutes * 60:
            return {"success": False, "error": "Alert is in cooldown period."}

    subject = f"[Agentcc] Alert: {event_type.replace('.', ' ').title()}"
    body = _render_email_body(alert.name, event_type, context or {})

    try:
        if alert.provider == "sendgrid":
            result = _send_via_sendgrid(config, recipients, subject, body)
        elif alert.provider == "resend":
            result = _send_via_resend(config, recipients, subject, body)
        elif alert.provider == "smtp":
            result = _send_via_smtp(config, recipients, subject, body)
        else:
            return {"success": False, "error": f"Unknown provider: {alert.provider}"}

        # Update last_triggered_at on success (skip for test sends)
        if result.get("success") and not recipient_override:
            alert.last_triggered_at = datetime.now(UTC)
            alert.save(update_fields=["last_triggered_at"])

        return result

    except Exception as e:  # noqa: BLE001 - alert delivery is best-effort
        logger.warning("Failed to send alert email (%s)", type(e).__name__)
        return {"success": False, "error": EMAIL_DELIVERY_ERROR}


def _render_email_body(alert_name, event_type, context):
    """Render a simple HTML email body."""
    import html

    alert_name = html.escape(str(alert_name))
    event_type = html.escape(str(event_type))

    details_html = ""
    if context:
        rows = "".join(
            f"<tr><td style='padding:4px 8px;font-weight:bold'>{html.escape(str(k))}</td>"
            f"<td style='padding:4px 8px'>{html.escape(str(v))}</td></tr>"
            for k, v in context.items()
        )
        details_html = (
            f"<table style='margin-top:12px;border-collapse:collapse'>{rows}</table>"
        )

    return f"""
    <div style="font-family:sans-serif;max-width:600px;margin:0 auto">
        <div style="background:#1a1a2e;color:#fff;padding:16px 24px;border-radius:8px 8px 0 0">
            <h2 style="margin:0;font-size:18px">Agentcc Gateway Alert</h2>
        </div>
        <div style="padding:24px;border:1px solid #e0e0e0;border-top:none;border-radius:0 0 8px 8px">
            <p style="margin:0 0 8px"><strong>Alert:</strong> {alert_name}</p>
            <p style="margin:0 0 8px"><strong>Event:</strong> {event_type}</p>
            {details_html}
            <hr style="margin:16px 0;border:none;border-top:1px solid #e0e0e0">
            <p style="color:#888;font-size:12px;margin:0">
                This alert was sent by Agentcc Gateway. Manage alerts in your dashboard settings.
            </p>
        </div>
    </div>
    """


def _send_via_sendgrid(config, recipients, subject, body):
    """Send email via SendGrid API."""
    api_key = config.get("api_key", "")
    from_email = config.get("from_email", "alerts@agentcc-gateway.com")

    if not api_key:
        return {"success": False, "error": "SendGrid API key not configured."}

    personalizations = [{"to": [{"email": r} for r in recipients]}]

    resp = requests.post(
        "https://api.sendgrid.com/v3/mail/send",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "personalizations": personalizations,
            "from": {"email": from_email},
            "subject": subject,
            "content": [{"type": "text/html", "value": body}],
        },
        timeout=15,
    )

    if resp.status_code in (200, 202):
        return {"success": True}
    return {
        "success": False,
        "error": f"SendGrid error (HTTP {resp.status_code}): {resp.text[:200]}",
    }


def _send_via_resend(config, recipients, subject, body):
    """Send email via Resend API."""
    api_key = config.get("api_key", "")
    from_email = config.get("from_email", "alerts@agentcc-gateway.com")

    if not api_key:
        return {"success": False, "error": "Resend API key not configured."}

    resp = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": from_email,
            "to": recipients,
            "subject": subject,
            "html": body,
        },
        timeout=15,
    )

    if resp.status_code in (200, 201):
        return {"success": True}
    return {
        "success": False,
        "error": f"Resend error (HTTP {resp.status_code}): {resp.text[:200]}",
    }


def _send_via_smtp(config, recipients, subject, body):
    """Send email via SMTP."""
    host = config.get("host", "")
    port = config.get("port", 587)
    username = config.get("username", "")
    password = config.get("password", "")
    from_email = config.get("from_email", "")
    use_tls = config.get("use_tls", True)

    if not host:
        return {"success": False, "error": "SMTP host and from_email are required."}

    try:
        clean_host, port_int, addresses = resolve_public_smtp_target(
            host,
            port,
            error_message=SMTP_PRIVATE_HOST_ERROR,
        )
    except ValueError:
        return {"success": False, "error": SMTP_PRIVATE_HOST_ERROR}

    if not from_email:
        return {"success": False, "error": "SMTP host and from_email are required."}

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_email
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(body, "html"))

    server = None
    try:
        server = smtplib.SMTP(addresses[0], port_int, timeout=15)
        server.__dict__["_host"] = clean_host.rstrip(".")
        if use_tls:
            server.starttls()
        if username and password:
            server.login(username, password)
        server.sendmail(from_email, recipients, msg.as_string())
        return {"success": True}
    except OSError as exc:
        # smtplib.SMTPException and ssl.SSLError subclass OSError.
        logger.warning("Failed to send alert email via SMTP (%s)", type(exc).__name__)
        return {"success": False, "error": EMAIL_DELIVERY_ERROR}
    finally:
        if server:
            try:
                server.quit()
            except Exception:
                pass


@temporal_activity(max_retries=0, time_limit=120, queue=ALERT_EMAIL_QUEUE)
def send_alert_email_activity(alert_id, event_type, context):
    """Send one alert email off the request path.

    Log ingestion started the alert's cooldown when it fired, so this sends
    without checking it again, and a provider that fails is not retried until
    the cooldown ends. A failed send is kept on the alert as its last delivery
    error; a sent one clears it.
    """
    from agentcc.models import AgentccEmailAlert

    alert = AgentccEmailAlert.no_workspace_objects.filter(
        id=alert_id, is_active=True, deleted=False
    ).first()
    if alert is None:
        return
    result = send_alert_email(alert, event_type, context, check_cooldown=False)
    if result.get("success"):
        clear_delivery_error(alert.id)
        return
    error = safe_delivery_error(result.get("error"))
    logger.warning("Alert email %s for %s not sent: %s", alert_id, event_type, error)
    record_delivery_error(alert.id, error)


# --- Gateway V2 additive helpers ---

NO_RECIPIENTS = "No recipients configured."

INVALID_CONFIG = "Invalid provider configuration."

SMTP_FIELDS_REQUIRED = "SMTP host and from_email are required."

SMTP_HOST_REFUSED = (
    "The SMTP host was refused: it does not resolve, or it resolves to a "
    "loopback, link-local, cloud metadata or private address, or the port is "
    "a database port."
)

SENDGRID_KEY_MISSING = "SendGrid API key not configured."

RESEND_KEY_MISSING = "Resend API key not configured."

SMTP_CONNECT_FAILED = "Could not connect to the SMTP server."

SMTP_AUTH_FAILED = "The SMTP server did not accept the username and password."

SMTP_REFUSED = "The SMTP server refused the sender, a recipient or the message."

PROVIDER_REFUSED = (
    "The email provider refused the request. Check the API key and the from address."
)

PROVIDER_UNREACHABLE = "Could not reach the email provider."

SEND_FAILED = (
    "The email could not be sent. Check the alert's provider settings and try again."
)

_PUBLIC_ERRORS = frozenset(
    {
        NO_RECIPIENTS,
        INVALID_CONFIG,
        SMTP_FIELDS_REQUIRED,
        SMTP_HOST_REFUSED,
        SENDGRID_KEY_MISSING,
        RESEND_KEY_MISSING,
        SMTP_CONNECT_FAILED,
        SMTP_AUTH_FAILED,
        SMTP_REFUSED,
        PROVIDER_REFUSED,
        PROVIDER_UNREACHABLE,
        SEND_FAILED,
    }
)


def public_error(error):
    """What a user may be shown, and last_error may hold, for a failed send:
    this module's fixed message for it, else SEND_FAILED. Never the provider's
    or the server's own text (an older last_error may still hold one)."""
    return error if error in _PUBLIC_ERRORS else SEND_FAILED


_SMTP_REFUSALS = (
    smtplib.SMTPSenderRefused,
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPDataError,
)


def _failure_reason(provider, exc):
    """The fixed message for a send that raised ``exc``."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return SMTP_AUTH_FAILED
    if isinstance(exc, _SMTP_REFUSALS):
        return SMTP_REFUSED
    if isinstance(exc, smtplib.SMTPConnectError):
        return SMTP_CONNECT_FAILED
    if isinstance(exc, requests.RequestException):
        return PROVIDER_UNREACHABLE
    if isinstance(exc, smtplib.SMTPException | ssl.SSLError):
        return SEND_FAILED
    if provider == "smtp" and isinstance(exc, OSError):
        # Refused, unreachable or timed out at every checked address.
        return SMTP_CONNECT_FAILED
    return SEND_FAILED


def send_alert_digest(alert, pending):
    """Send an alert's pending events (alert_dispatcher state) as one email."""
    event_types = sorted(pending)
    labels = [event_label(event) for event in event_types]
    if len(labels) == 1:
        subject = f"[Agentcc] Alert: {labels[0]}"
    else:
        subject = f"[Agentcc] Alert: {alert.name}: {', '.join(labels)}"
    body = _render_digest_body(
        alert, [(event, pending[event]) for event in event_types]
    )
    return deliver_email(alert, alert.recipients, subject, body)


def event_label(event_type):
    from agentcc.models.email_alert import AgentccEmailAlert

    labels = dict(AgentccEmailAlert.EVENT_CHOICES)
    labels["test.email"] = "Test Email"
    return labels.get(event_type) or str(event_type).replace(".", " ").title()


def deliver_email(alert, recipients, subject, body):
    """Send one email through the alert's stored provider (SMTP, SendGrid, Resend).

    Never raises: a failure comes back as {"success": False, "error", "detail"},
    where "error" is one of this module's fixed messages (public_error) and
    "detail", when there is one, the provider's or the server's own text for
    the server log only.
    """
    if not recipients:
        return {"success": False, "error": NO_RECIPIENTS}

    config = {}
    if alert.encrypted_config:
        try:
            config = CredentialManager.decrypt(bytes(alert.encrypted_config))
        except Exception:  # noqa: BLE001 - boundary exception handling
            return {"success": False, "error": INVALID_CONFIG}

    try:
        if alert.provider == "sendgrid":
            result = _send_via_sendgrid(config, recipients, subject, body)
        elif alert.provider == "resend":
            result = _send_via_resend(config, recipients, subject, body)
        elif alert.provider == "smtp":
            result = _send_via_smtp(config, recipients, subject, body)
        else:
            result = {
                "success": False,
                "error": SEND_FAILED,
                "detail": f"Unknown provider: {alert.provider}",
            }
    except Exception as e:
        logger.warning(
            "alert_email_provider_failed",
            extra={"alert_id": str(alert.id), "provider": alert.provider},
            exc_info=True,
        )
        return {
            "success": False,
            "error": _failure_reason(alert.provider, e),
            "detail": f"{type(e).__name__}: {e}",
        }
    if result.get("success"):
        return result
    error = result.get("error")
    return {
        "success": False,
        "error": public_error(error),
        "detail": result.get("detail") or error,
    }


def _render_digest_body(alert, items):
    """The HTML body for one or more pending events (ASCII-only template)."""
    import html

    from agentcc.services.alert_dispatcher import THRESHOLD_EVENTS

    sections = []
    for event_type, item in items:
        # A threshold event is recorded once per minute while it holds.
        count_label = (
            "Checks over threshold" if event_type in THRESHOLD_EVENTS else "Occurrences"
        )
        rows = {
            "Event": f"{event_label(event_type)} ({event_type})",
            count_label: item.get("count") or 1,
            "First seen (UTC)": item.get("first_at") or "",
            "Last seen (UTC)": item.get("last_at") or "",
            **(item.get("context") or {}),
        }
        cells = "".join(
            f"<tr><td style='padding:4px 8px;font-weight:bold'>{html.escape(str(k))}</td>"
            f"<td style='padding:4px 8px'>{html.escape(str(v))}</td></tr>"
            for k, v in rows.items()
            if v not in ("", None)
        )
        sections.append(
            f"<table style='margin-top:12px;border-collapse:collapse'>{cells}</table>"
        )
    cooldown = (
        f"At most one email every {alert.cooldown_minutes} minutes for this alert;"
        " events in between are sent together in the next email."
        if alert.cooldown_minutes > 0
        else "This alert has no cooldown."
    )
    return f"""
    <div style="font-family:sans-serif;max-width:600px;margin:0 auto">
        <div style="background:#1a1a2e;color:#fff;padding:16px 24px;border-radius:8px 8px 0 0">
            <h2 style="margin:0;font-size:18px">Agentcc Gateway Alert</h2>
        </div>
        <div style="padding:24px;border:1px solid #e0e0e0;border-top:none;border-radius:0 0 8px 8px">
            <p style="margin:0 0 8px"><strong>Alert:</strong> {html.escape(str(alert.name))}</p>
            {"".join(sections)}
            <hr style="margin:16px 0;border:none;border-top:1px solid #e0e0e0">
            <p style="color:#888;font-size:12px;margin:0">
                {html.escape(cooldown)} Manage alerts in Gateway Settings.
            </p>
        </div>
    </div>
    """

import logging
import re
import smtplib
import ssl
from contextlib import contextmanager
from datetime import UTC, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid, parseaddr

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


def send_alert_email(alert, event_type, context=None):
    """Send one event as an email of its own (send_alert_email_activity)."""
    subject = f"[Future AGI] Alert: {event_type.replace('.', ' ').title()}"
    body = _render_email_body(alert.name, event_type, context or {})
    result = deliver_email(alert, alert.recipients, subject, body)
    if result.get("success"):
        alert.last_triggered_at = datetime.now(UTC)
        alert.save(update_fields=["last_triggered_at"])
    return result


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
            <h2 style="margin:0;font-size:18px">Future AGI Gateway Alert</h2>
        </div>
        <div style="padding:24px;border:1px solid #e0e0e0;border-top:none;border-radius:0 0 8px 8px">
            <p style="margin:0 0 8px"><strong>Alert:</strong> {alert_name}</p>
            <p style="margin:0 0 8px"><strong>Event:</strong> {event_type}</p>
            {details_html}
            <hr style="margin:16px 0;border:none;border-top:1px solid #e0e0e0">
            <p style="color:#888;font-size:12px;margin:0">
                This alert was sent by Future AGI Gateway. Manage alerts in your dashboard settings.
            </p>
        </div>
    </div>
    """


PROVIDER_TIMEOUT = 15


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
        timeout=PROVIDER_TIMEOUT,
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
        timeout=PROVIDER_TIMEOUT,
    )

    if resp.status_code in (200, 201):
        return {"success": True}
    return {
        "success": False,
        "error": f"Resend error (HTTP {resp.status_code}): {resp.text[:200]}",
    }


# In the saved settings of an SMTP alert: true for a new one, and once its connection was
# changed (serializers.email_alert).
VERIFY_CERTIFICATE = "verify_certificate"


def _send_via_smtp(config, recipients, subject, body, unverified=None):
    """Send email via SMTP. The result says what the server's answers mean for the alert:
    ``certificate_unverified`` once that is known, also when the send failed, and
    ``unconfirmed`` when the server has the mail and did not say so in time.

    ``unverified``: what was found the last time for an alert that does not ask for the
    check (certificate_unverified), None when nobody looked yet or somebody asks again."""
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
    msg["Date"] = formatdate(usegmt=True)
    domain = parseaddr(from_email)[1].rpartition("@")[2]
    msg["Message-ID"] = make_msgid(domain=domain or None)
    msg.attach(MIMEText(body, "html"))
    target = (addresses[0], port_int, clean_host.rstrip("."))

    def send(tls):
        confirmed = _send_one_mail(
            target,
            tls,
            (username, password),
            (from_email, recipients, msg.as_string()),
        )
        return (
            {"success": True} if confirmed else {"success": True, "unconfirmed": True}
        )

    found = {}
    try:
        if not use_tls:
            return send(None)
        if config.get(VERIFY_CERTIFICATE) is True:
            return send(ssl.create_default_context()) | {
                "certificate_unverified": False
            }
        # An alert from before the certificate was part of its settings goes on until
        # its connection is changed. The page says so.
        if unverified is False:
            try:
                return send(ssl.create_default_context())
            except ssl.SSLCertVerificationError:
                found = {"certificate_unverified": True}
        result = send(_any_certificate())
        if unverified is None and "unconfirmed" not in result:
            # After the mail, and in a connection of its own: a server that takes one
            # connection in a short time gets the mail with it, as before the check.
            verified = _certificate_verifies(target)
            if verified is not None:
                found = {"certificate_unverified": not verified}
        return result | found
    except OSError as exc:
        # smtplib.SMTPException and ssl.SSLError subclass OSError.
        logger.warning("Failed to send alert email via SMTP (%s)", type(exc).__name__)
        return {"success": False, "error": _failure_reason("smtp", exc), **found}


def _any_certificate():
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _watch_hand_over(server):
    """A list that gets an entry once the server has the whole mail: smtplib sends its
    commands as text and the mail as bytes, up to the line that ends it."""
    handed_over, send = [], server.send

    def watched(data):
        send(data)
        if isinstance(data, bytes) and data.endswith(b"\r\n.\r\n"):
            handed_over.append(True)

    server.send = watched
    return handed_over


@contextmanager
def _smtp_server(target, tls):
    """One connection to the checked address of an SMTP server. ``tls``: the context for
    STARTTLS, None without."""
    address, port, host = target
    server = smtplib.SMTP(address, port, timeout=PROVIDER_TIMEOUT)
    try:
        server.__dict__["_host"] = host  # the name that the certificate is for
        if tls is not None:
            server.starttls(context=tls)
        yield server
    finally:
        try:
            server.quit()
        except Exception:
            pass


def _send_one_mail(target, tls, login, mail):
    """Send one mail in one connection. Returns whether the server confirmed it: one that
    has the whole mail and is slow to say so does not get it again, which would bring it
    twice."""
    with _smtp_server(target, tls) as server:
        handed_over = _watch_hand_over(server)
        if all(login):
            server.login(*login)
        try:
            server.sendmail(*mail)
        except smtplib.SMTPServerDisconnected as exc:
            if not (handed_over and isinstance(exc.__context__, TimeoutError)):
                raise
            return False
    return True


def _certificate_verifies(target):
    """Whether the certificate of a mail server can be verified, None when it did not come
    to that. Sends nothing, neither a mail nor the password."""
    try:
        with _smtp_server(target, ssl.create_default_context()):
            return True
    except ssl.SSLCertVerificationError:
        return False
    except OSError:
        return None


@temporal_activity(max_retries=0, time_limit=120, queue=ALERT_EMAIL_QUEUE)
def send_alert_email_activity(alert_id, event_type, context):
    """Send one alert email off the request path.

    Nothing starts it any more (alert_dispatcher sends the events of the log): it
    sends what a version before that had queued when the server was updated. Its
    cooldown had started then. A failed send is kept on the alert as its last
    delivery error; a sent one clears it.
    """
    from agentcc.models import AgentccEmailAlert

    alert = AgentccEmailAlert.no_workspace_objects.filter(
        id=alert_id, is_active=True, deleted=False
    ).first()
    if alert is None:
        return
    result = send_alert_email(alert, event_type, context)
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

SMTP_CERTIFICATE_UNVERIFIED = (
    "The certificate of the SMTP server could not be verified, so nothing was sent. It "
    "has ended, is for another host name, or comes from an authority that this "
    "installation does not know. For an authority of your own, set SSL_CERT_FILE for "
    "the service that sends alerts."
)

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
        SMTP_CERTIFICATE_UNVERIFIED,
        PROVIDER_REFUSED,
        PROVIDER_UNREACHABLE,
        SEND_FAILED,
        SMTP_PRIVATE_HOST_ERROR,
    }
)


def public_error(error):
    """What a user may be shown, and last_error may hold, for a failed send:
    this module's fixed message for it, a provider's HTTP status, else SEND_FAILED.
    Never the provider's or the server's own text (an older last_error may still hold
    one)."""
    if _PROVIDER_HTTP_ERROR.match(str(error or "")):
        return safe_delivery_error(error)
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
    if provider == "smtp" and isinstance(exc, ssl.SSLCertVerificationError):
        return SMTP_CERTIFICATE_UNVERIFIED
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
        subject = f"[Future AGI] Alert: {labels[0]}"
    else:
        subject = f"[Future AGI] Alert: {alert.name}: {', '.join(labels)}"
    body = _render_digest_body(
        alert, [(event, pending[event]) for event in event_types]
    )
    return deliver_email(alert, alert.recipients, subject, body)


def send_test_email(alert, recipient=None):
    """Send a test email through the alert's stored provider now, to its recipients or
    to ``recipient``. The cooldown neither stops it nor starts with it: the first real
    event after a test is sent. One that works ends the wait of the failed sends."""
    from agentcc.services.alert_dispatcher import note_test

    result = deliver_email(
        alert,
        [recipient] if recipient else alert.recipients,
        f"[Future AGI] Alert: {event_label('test.email')}",
        _render_email_body(
            alert.name,
            "test.email",
            {"message": "This is a test email from Future AGI Gateway."},
        ),
        look_again=True,
    )
    note_test(alert, result)
    return result


def event_label(event_type):
    from agentcc.models.email_alert import AgentccEmailAlert

    labels = dict(AgentccEmailAlert.EVENT_CHOICES)
    labels["test.email"] = "Test Email"
    return labels.get(event_type) or str(event_type).replace(".", " ").title()


def deliver_email(alert, recipients, subject, body, look_again=False):
    """Send one email through the alert's stored provider (SMTP, SendGrid, Resend).

    Never raises: a failure comes back as {"success": False, "error"}, where "error" is
    one of this module's fixed messages or a provider's HTTP status (public_error). The
    provider's or the server's own text goes nowhere. "unconfirmed" and
    "certificate_unverified" are those of _send_via_smtp. ``look_again``: look at the
    certificate of a mail server also when it is known.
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
            known = (alert.dispatch_state or {}).get("certificate_unverified")
            result = _send_via_smtp(
                config,
                recipients,
                subject,
                body,
                unverified=None if look_again else known,
            )
        else:
            result = {"success": False, "error": SEND_FAILED}
    except requests.ReadTimeout:
        # The provider has the whole request (as in _send_one_mail).
        return {"success": True, "unconfirmed": True}
    except Exception as e:  # noqa: BLE001 - boundary exception handling
        # The class only: the text, which can quote a password, is for the caller.
        logger.warning("Failed to send alert email (%s)", type(e).__name__)
        return {"success": False, "error": _failure_reason(alert.provider, e)}
    if result.get("success"):
        return result
    return result | {"error": public_error(result.get("error"))}


def _budget_rows(budgets, more):
    """A row for each budget: what the gateway said, when, and of which request."""
    listed = sorted(budgets.values(), key=lambda b: b.get("at") or "")
    rows: dict[str, str | list[str]] = {}
    for number, budget in enumerate(listed, start=1):
        context = budget.get("context") or {}
        model = [context.get("model"), context.get("provider")]
        facts = {
            "Key": context.get("api_key_name") or context.get("api_key_id"),
            "Request": context.get("request_id"),
            "Model": ", ".join(str(part) for part in model if part),
        }
        rows[f"Budget {number}"] = [
            context.get("warning_message")
            or context.get("error_message")
            or context.get("error_code")
            or "Used up",
            _short_time(budget.get("at")),
            *(f"{name}: {value}" for name, value in facts.items() if value),
        ]
    if more:
        rows["More"] = f"and {more} more, named in the next email"
    return rows


def _short_time(at):
    """An ISO 8601 time as "26 Dec, 14:54 UTC"."""
    try:
        time = datetime.fromisoformat(at).astimezone(UTC)
    except (TypeError, ValueError):
        return str(at or "")
    return f"{time.day} {time:%b, %H:%M} UTC"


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
        budgets = item.get("budgets")
        if budgets:
            rows = {
                "Event": rows["Event"],
                count_label: rows[count_label],
                **_budget_rows(budgets, item.get("more")),
            }
        cells = "".join(
            f"<tr><td style='padding:4px 8px;font-weight:bold;vertical-align:top'>"
            f"{html.escape(str(name))}</td><td style='padding:4px 8px'>"
            + "<br>".join(
                html.escape(str(line))
                for line in (value if isinstance(value, list) else [value])
                if line
            )
            + "</td></tr>"
            for name, value in rows.items()
            if value not in ("", None)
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
            <h2 style="margin:0;font-size:18px">Future AGI Gateway Alert</h2>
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
